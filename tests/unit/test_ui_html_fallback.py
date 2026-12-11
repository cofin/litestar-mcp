"""Unit tests for SEP-1865 MCP Apps HTML fallback rendering and dual UI surface registration."""

import re
from typing import Any, Literal, cast

import pytest
from litestar import Litestar, get
from litestar.testing import AsyncTestClient

from litestar_mcp import MCP, LitestarMCP
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.config import A2UI_EXTENSION, A2UI_MIME_TYPE, UI_EXTENSION, UI_MIME_TYPE
from litestar_mcp.mcp.ui._html import _resolve_json_pointer, _safe_script_json, render_mcp_app_html
from litestar_mcp.mcp.ui.a2ui import decode_a2ui_messages
from litestar_mcp.mcp.ui.builder import (
    Button,
    CallMcpToolAction,
    Card,
    Chart,
    ChartSeries,
    Column,
    DataBinding,
    EventAction,
    Form,
    Input,
    Row,
    Table,
    TableColumn,
    Text,
    UISurface,
    register_dual_ui_surface,
)
from tests.unit.conftest import mcp_post_async


def _build_full_surface() -> UISurface:
    return UISurface(
        surface_id="analytics-panel",
        title="Analytics Panel",
        data_model={
            "summary": "Live metrics ready",
            "filter": {"query": "orders", "limit": 10},
            "rows": [
                {"id": "ord-1", "status": "paid"},
                {"id": "ord-2", "status": "shipped"},
            ],
            "metrics": [
                {"month": "Jan", "revenue": 120},
                {"month": "Feb", "revenue": 180},
            ],
        },
        root=Card(
            id="root-card",
            title="Analytics",
            subtitle=DataBinding("/summary"),
            children=(
                Column(
                    id="main-col",
                    gap=12,
                    align="stretch",
                    children=(
                        Text(id="heading", text="Revenue Overview", variant="h1"),
                        Row(
                            id="toolbar-row",
                            gap=8,
                            align="center",
                            children=(
                                Button(
                                    id="refresh-btn",
                                    label="Refresh",
                                    variant="primary",
                                    disabled=DataBinding("/ui/loading"),
                                    action=CallMcpToolAction(
                                        name="refresh_metrics",
                                        arguments={"query": DataBinding("/filter/query")},
                                        target_data_path="/metrics",
                                    ),
                                ),
                                Button(
                                    id="ping-btn",
                                    label="Emit Event",
                                    variant="secondary",
                                    action=EventAction(
                                        name="analytics.viewed",
                                        context={"query": DataBinding("/filter/query")},
                                    ),
                                ),
                            ),
                        ),
                        Form(
                            id="filter-form",
                            title="Filter Metrics",
                            submit_label="Apply",
                            action=CallMcpToolAction(name="filter_metrics"),
                            fields=(
                                Input(
                                    id="in-query",
                                    name="query",
                                    label="Query",
                                    input_type="text",
                                    value=DataBinding("/filter/query"),
                                    placeholder="Search...",
                                    required=True,
                                ),
                                Input(
                                    id="in-limit",
                                    name="limit",
                                    label="Limit",
                                    input_type="number",
                                    value=DataBinding("/filter/limit"),
                                ),
                                Input(
                                    id="in-email",
                                    name="notify_email",
                                    label="Notify Email",
                                    input_type="email",
                                    value="ops@example.com",
                                ),
                                Input(
                                    id="in-notes",
                                    name="notes",
                                    label="Notes",
                                    input_type="textarea",
                                    value="Monthly snapshot",
                                ),
                                Input(
                                    id="in-region",
                                    name="region",
                                    label="Region",
                                    input_type="select",
                                    value="us",
                                    options=("us", "eu", "apac"),
                                ),
                                Input(
                                    id="in-live",
                                    name="live",
                                    label="Live Mode",
                                    input_type="checkbox",
                                    value=True,
                                ),
                            ),
                        ),
                        Table(
                            id="orders-table",
                            caption="Recent Orders",
                            columns=(
                                TableColumn(key="id", label="Order ID"),
                                TableColumn(key="status", label="Status"),
                            ),
                            rows=DataBinding("/rows"),
                        ),
                        Chart(
                            id="bar-chart",
                            chart_type="bar",
                            label_key="month",
                            title="Monthly Revenue (Bar)",
                            series=(ChartSeries(label="Revenue", value_key="revenue", color="#2563eb"),),
                            data=DataBinding("/metrics"),
                        ),
                        Chart(
                            id="line-chart",
                            chart_type="line",
                            label_key="month",
                            title="Monthly Revenue (Line)",
                            series=(ChartSeries(label="Revenue", value_key="revenue"),),
                            data=DataBinding("/metrics"),
                        ),
                        Chart(
                            id="pie-chart",
                            chart_type="pie",
                            label_key="month",
                            title="Monthly Revenue (Pie)",
                            series=(ChartSeries(label="Revenue", value_key="revenue"),),
                            data=DataBinding("/metrics"),
                        ),
                    ),
                ),
            ),
        ),
    )


def test_render_full_surface_mcp_app_html() -> None:
    """All 9 components render into a self-contained, iframe-safe SEP-1865 HTML5 document."""
    surface = _build_full_surface()
    rendered = surface.to_mcp_app_html(initial_data=surface.data_model)

    assert rendered.startswith("<!DOCTYPE html>")
    assert "<form " in rendered
    assert "<input " in rendered
    assert "<textarea " in rendered
    assert "<select " in rendered
    assert "<table " in rendered
    assert rendered.count('<svg role="img"') == 3
    assert 'data-a2ui-path="/summary"' in rendered
    assert 'data-a2ui-path="/rows"' in rendered
    assert 'data-mcp-tool="refresh_metrics"' in rendered
    assert 'data-mcp-tool="filter_metrics"' in rendered
    assert 'data-a2ui-event="analytics.viewed"' in rendered
    assert "ui/notifications/tool-result" in rendered
    assert "updateDataModel" in rendered
    assert 'method: "tools/call"' in rendered
    assert "window.parent.postMessage" in rendered
    assert 'id="a2ui-initial-data"' in rendered
    assert "ord-1" in rendered
    assert "shipped" in rendered

    for forbidden in (
        "window.alert",
        "window.confirm",
        "window.prompt",
        "window.open",
        "innerHTML",
        "http://",
        "https://",
    ):
        assert forbidden not in rendered


@pytest.mark.parametrize(
    ("payload", "forbidden_fragments"),
    [
        ("<script>alert(1)</script>", ("<script>alert(1)", "<script>alert(1)</script>")),
        ("</script><svg onload=1>", ("</script><svg", "<svg onload=1>")),
        ("</script><img onerror=x>", ("</script><img", "<img onerror=x>")),
        ('" onmouseover="x', ('" onmouseover="x',)),
        ('" onload="x', ('" onload="x',)),
    ],
)
def test_html_renderer_escapes_xss_and_script_breakouts(
    payload: str,
    forbidden_fragments: tuple[str, ...],
) -> None:
    """XSS payloads in components and initial_data are escaped in HTML and #a2ui-initial-data."""
    surface = UISurface(
        surface_id="xss-check",
        title=payload,
        root=Card(
            id="card",
            title=payload,
            subtitle=DataBinding("/subtitle"),
            children=(
                Text(id="txt", text=payload, variant="body"),
                Button(id="btn", label=payload, action=EventAction(name="act")),
                Table(
                    id="tbl",
                    columns=(TableColumn(key="val", label=payload),),
                    rows=DataBinding("/rows"),
                ),
                Chart(
                    id="ch",
                    chart_type="bar",
                    label_key="lbl",
                    title=payload,
                    series=(ChartSeries(label=payload, value_key="v"),),
                    data=DataBinding("/pts"),
                ),
            ),
        ),
    )
    initial_data = {
        "subtitle": payload,
        "rows": [{"val": payload}],
        "pts": [{"lbl": payload, "v": 10}],
        "raw": payload,
    }
    rendered = render_mcp_app_html(surface, initial_data=initial_data)

    for fragment in forbidden_fragments:
        assert fragment not in rendered

    match = re.search(
        r'<script id="a2ui-initial-data" type="application/json">(.*?)</script>',
        rendered,
        re.DOTALL,
    )
    assert match is not None
    json_block = match.group(1)
    if "</script>" in payload:
        assert r"<\/script>" in json_block
    assert decode_json(json_block) == initial_data


def test_safe_script_json_escapes_line_separators_and_close_tags() -> None:
    """_safe_script_json escapes </, <, U+2028, and U+2029 while preserving JSON validity."""
    raw = {"text": "</script>\u2028\u2029<script>alert(1)</script>"}
    encoded = _safe_script_json(raw)
    assert r"<\/script>" in encoded
    assert "\\u2028" in encoded
    assert "\\u2029" in encoded
    assert "<script>" not in encoded
    assert decode_json(encoded) == raw


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("/a~1b", "slash"),
        ("/m~0n", "tilde"),
        ("/~01", "tilde-one"),
        ("/nested/items/1/name", "second"),
        ("/missing", None),
        ("/nested/items/99", None),
        ("no-leading-slash", None),
        (
            "",
            {
                "a/b": "slash",
                "m~n": "tilde",
                "~1": "tilde-one",
                "nested": {"items": [{"name": "first"}, {"name": "second"}]},
            },
        ),
    ],
)
def test_resolve_json_pointer_rfc6901(pointer: str, expected: Any) -> None:
    """_resolve_json_pointer handles RFC 6901 escaping (~1 before ~0) and array indices."""
    doc = {
        "a/b": "slash",
        "m~n": "tilde",
        "~1": "tilde-one",
        "nested": {"items": [{"name": "first"}, {"name": "second"}]},
    }
    assert _resolve_json_pointer(doc, pointer) == expected
    assert _resolve_json_pointer(None, pointer) is None


@pytest.mark.parametrize("chart_type", ["bar", "line", "pie"])
@pytest.mark.parametrize(
    "data",
    [
        [],
        [{"month": "Jan", "val": 0}, {"month": "Feb", "val": 0}],
        [{"month": "Only", "val": 42}],
    ],
)
def test_chart_svg_handles_empty_zero_and_single_point(
    chart_type: Literal["bar", "line", "pie"],
    data: list[dict[str, Any]],
) -> None:
    """Charts render accessible inline SVGs without ZeroDivisionError on empty, zero, or single data."""
    surface = UISurface(
        surface_id="chart-edge",
        root=Chart(
            id="c1",
            chart_type=chart_type,
            label_key="month",
            series=(ChartSeries(label="Value", value_key="val"),),
            data=data,
        ),
    )
    rendered = surface.to_mcp_app_html()
    assert '<svg role="img"' in rendered
    assert "</svg>" in rendered


def test_table_with_bound_rows_handles_none_and_populated_initial_data() -> None:
    """Table with @path rows renders an empty tbody when initial_data is None and rows when present."""
    surface = UISurface(
        surface_id="tbl-surface",
        root=Table(
            id="t1",
            columns=(TableColumn(key="id", label="ID"), TableColumn(key="name", label="Name")),
            rows=DataBinding("/rows"),
        ),
    )

    empty_html = surface.to_mcp_app_html(initial_data=None)
    assert "<tbody></tbody>" in empty_html

    populated_html = surface.to_mcp_app_html(initial_data={"rows": [{"id": "1", "name": "Widget"}]})
    assert "<tr><td>1</td><td>Widget</td></tr>" in populated_html


@pytest.mark.asyncio
async def test_register_dual_ui_surface_on_litestar_mcp() -> None:
    """register_dual_ui_surface(plugin, surface) advertises and serves both A2UI and SEP-1865 UI."""
    plugin = LitestarMCP()
    surface = _build_full_surface()
    tool_meta = register_dual_ui_surface(plugin, surface, include_data_model=True)

    @get("/run-analytics", mcp_tool="run_analytics", mcp_tool_meta=tool_meta, sync_to_thread=False)
    def run_analytics() -> dict[str, Any]:
        return surface.data_model or {}

    app = Litestar(route_handlers=[run_analytics], plugins=[plugin])

    async with AsyncTestClient(app=app) as client:
        discover_resp = await mcp_post_async(client, "server/discover")
        assert discover_resp.status_code == 200
        extensions = discover_resp.json()["result"]["capabilities"]["extensions"]
        assert A2UI_EXTENSION in extensions
        assert UI_EXTENSION in extensions
        assert UI_MIME_TYPE in extensions[UI_EXTENSION]["mimeTypes"]

        tools_resp = await mcp_post_async(client, "tools/list")
        assert tools_resp.status_code == 200
        tool_entry = next(item for item in tools_resp.json()["result"]["tools"] if item["name"] == "run_analytics")
        assert tool_entry["_meta"][A2UI_EXTENSION]["resourceUri"] == "a2ui://analytics-panel"
        assert tool_entry["_meta"][A2UI_EXTENSION]["mimeType"] == A2UI_MIME_TYPE
        assert tool_entry["_meta"][A2UI_EXTENSION]["structuredContentSurfaceId"] == "analytics-panel"
        assert tool_entry["_meta"]["ui"]["resourceUri"] == "ui://analytics-panel.html"

        list_resp = await mcp_post_async(client, "resources/list")
        assert list_resp.status_code == 200
        by_uri = {item["uri"]: item for item in list_resp.json()["result"]["resources"]}
        assert by_uri["a2ui://analytics-panel"]["mimeType"] == A2UI_MIME_TYPE
        assert by_uri["ui://analytics-panel.html"]["mimeType"] == UI_MIME_TYPE

        a2ui_read = await mcp_post_async(client, "resources/read", {"uri": "a2ui://analytics-panel"})
        assert a2ui_read.status_code == 200
        a2ui_contents = a2ui_read.json()["result"]["contents"]
        assert a2ui_contents[0]["mimeType"] == A2UI_MIME_TYPE
        decoded_messages = decode_a2ui_messages(a2ui_contents[0]["text"])
        assert len(decoded_messages) == 3

        ui_read = await mcp_post_async(client, "resources/read", {"uri": "ui://analytics-panel.html"})
        assert ui_read.status_code == 200
        ui_contents = ui_read.json()["result"]["contents"]
        assert ui_contents[0]["mimeType"] == UI_MIME_TYPE
        assert ui_contents[0]["text"].startswith("<!DOCTYPE html>")


@pytest.mark.asyncio
async def test_register_dual_ui_surface_on_standalone_mcp() -> None:
    """register_dual_ui_surface(mcp_app, surface) works cleanly on standalone MCP with custom URIs."""
    mcp_app = MCP("dual-ui-standalone")
    surface = UISurface(
        surface_id="orders",
        title="Orders",
        root=Text(id="hdr", text="Orders", variant="h2"),
    )
    tool_meta = register_dual_ui_surface(
        mcp_app,
        surface,
        a2ui_uri="a2ui://custom/orders",
        mcp_app_uri="ui://custom/orders.html",
    )

    @mcp_app.tool(meta=tool_meta, sync_to_thread=False)
    def list_orders() -> dict[str, Any]:
        return {"orders": []}

    async with AsyncTestClient(app=mcp_app.app) as client:
        discover_resp = await mcp_post_async(client, "server/discover")
        extensions = discover_resp.json()["result"]["capabilities"]["extensions"]
        assert A2UI_EXTENSION in extensions
        assert UI_EXTENSION in extensions

        list_resp = await mcp_post_async(client, "resources/list")
        uris = {item["uri"]: item["mimeType"] for item in list_resp.json()["result"]["resources"]}
        assert uris["a2ui://custom/orders"] == A2UI_MIME_TYPE
        assert uris["ui://custom/orders.html"] == UI_MIME_TYPE

        read_a2ui = await mcp_post_async(client, "resources/read", {"uri": "a2ui://custom/orders"})
        decoded = decode_a2ui_messages(read_a2ui.json()["result"]["contents"][0]["text"])
        assert len(decoded) == 2

        read_ui = await mcp_post_async(client, "resources/read", {"uri": "ui://custom/orders.html"})
        ui_text = read_ui.json()["result"]["contents"][0]["text"]
        assert ui_text.startswith("<!DOCTYPE html>")
        assert "Orders" in ui_text


@pytest.mark.parametrize(
    ("a2ui_uri", "mcp_app_uri"),
    [
        ("ui://wrong-scheme", None),
        ("a2ui://{surface}", None),
        ("a2ui://", None),
        (None, "a2ui://wrong-scheme"),
        (None, "ui://{surface}.html"),
        (None, "ui://"),
    ],
)
def test_register_dual_ui_surface_rejects_invalid_uris(
    a2ui_uri: str | None,
    mcp_app_uri: str | None,
) -> None:
    """register_dual_ui_surface raises ValueError for invalid schemes or URI templates."""
    plugin = LitestarMCP()
    surface = UISurface(surface_id="s1", root=Text(id="t1", text="hi"))
    with pytest.raises(ValueError):
        register_dual_ui_surface(plugin, surface, a2ui_uri=a2ui_uri, mcp_app_uri=mcp_app_uri)


def test_register_dual_ui_surface_rejects_invalid_target_and_surface() -> None:
    """register_dual_ui_surface raises TypeError when target or surface has an unsupported type."""
    surface = UISurface(surface_id="s1", root=Text(id="t1", text="hi"))
    with pytest.raises(TypeError, match="LitestarMCP or MCP"):
        register_dual_ui_surface(cast("Any", object()), surface)
    with pytest.raises(TypeError, match="UISurface"):
        register_dual_ui_surface(LitestarMCP(), cast("Any", "not-a-surface"))


@pytest.mark.parametrize(
    "expected_snippet",
    [
        "if (event.source !== window.parent)",
        '"__proto__"',
        '"constructor"',
        '"prototype"',
        "Object.prototype.hasOwnProperty.call",
        "pendingTargets",
        'el.getAttribute("data-a2ui-target-path")',
        'resMeta["org.a2ui/ui"]',
    ],
)
def test_html_runtime_script_enforces_security_and_target_path_wiring(expected_snippet: str) -> None:
    """_RUNTIME_SCRIPT enforces parent-window message origin, prototype-pollution guards, and target-path routing."""
    rendered = _build_full_surface().to_mcp_app_html()
    assert expected_snippet in rendered


def test_html_renderer_emits_target_data_path_for_button_and_form() -> None:
    """CallMcpToolAction.target_data_path renders data-a2ui-target-path on buttons and forms."""
    surface = UISurface(
        surface_id="target-path-check",
        data_model={"rows": [], "search": {"q": ""}},
        root=Column(
            id="col",
            children=(
                Button(
                    id="btn-load",
                    label="Load",
                    action=CallMcpToolAction(name="load_rows", target_data_path="/rows"),
                ),
                Form(
                    id="frm-search",
                    action=CallMcpToolAction(name="search_rows", target_data_path="/search/results"),
                    fields=(Input(id="q", name="q", label="Query"),),
                ),
            ),
        ),
    )
    rendered = surface.to_mcp_app_html()
    assert 'data-a2ui-target-path="/rows"' in rendered
    assert 'data-a2ui-target-path="/search/results"' in rendered

"""Unit tests for the native msgspec declarative UI builder and A2UI v1.0 compiler."""

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import msgspec
import pytest

from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_EXTENSION,
    A2UI_MCP_CATALOG_ID,
    A2UI_MIME_TYPE,
    decode_a2ui_messages,
)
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
)


def _build_composite_surface() -> UISurface:
    return UISurface(
        surface_id="orders-dashboard",
        title="Orders Dashboard",
        send_data_model=True,
        data_model={
            "order": {"id": "ord-42", "total": 125.5},
            "summary": "2 active orders",
            "rows": [{"id": "ord-42", "status": "shipped"}],
            "metrics": [{"month": "Jan", "revenue": 1200}],
        },
        root=Card(
            id="root-card",
            title="Orders",
            subtitle=DataBinding("/summary"),
            children=(
                Column(
                    id="main-col",
                    gap=16,
                    align="stretch",
                    children=(
                        Text(id="heading", text="Order Management", variant="h1"),
                        Row(
                            id="action-row",
                            gap=8,
                            align="center",
                            children=(
                                Button(
                                    id="refresh-btn",
                                    label="Refresh Order",
                                    variant="primary",
                                    disabled=DataBinding("/ui/busy"),
                                    action=CallMcpToolAction(
                                        name="get_order",
                                        arguments={
                                            "order_id": DataBinding("/order/id"),
                                            "nested": [DataBinding("/order/total")],
                                        },
                                        target_data_path="/order",
                                    ),
                                ),
                                Button(
                                    id="track-btn",
                                    label="Track Event",
                                    variant="secondary",
                                    action=EventAction(
                                        name="order.viewed",
                                        context={"order_id": DataBinding("/order/id")},
                                    ),
                                ),
                            ),
                        ),
                        Form(
                            id="order-form",
                            title="Update Order",
                            submit_label="Save Order",
                            action=CallMcpToolAction(
                                name="update_order",
                                arguments={"order_id": DataBinding("/order/id")},
                            ),
                            fields=(
                                Input(
                                    id="field-text",
                                    name="note",
                                    label="Note",
                                    input_type="text",
                                    value=DataBinding("/order/note"),
                                    placeholder="Optional note",
                                    required=False,
                                ),
                                Input(
                                    id="field-number",
                                    name="quantity",
                                    label="Quantity",
                                    input_type="number",
                                    value=2,
                                    required=True,
                                ),
                                Input(
                                    id="field-email",
                                    name="email",
                                    label="Customer Email",
                                    input_type="email",
                                    value="buyer@example.com",
                                ),
                                Input(
                                    id="field-textarea",
                                    name="comments",
                                    label="Comments",
                                    input_type="textarea",
                                ),
                                Input(
                                    id="field-select",
                                    name="priority",
                                    label="Priority",
                                    input_type="select",
                                    value="normal",
                                    options=("low", "normal", "high"),
                                ),
                                Input(
                                    id="field-checkbox",
                                    name="expedite",
                                    label="Expedite",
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
                            id="revenue-bar",
                            chart_type="bar",
                            label_key="month",
                            title="Monthly Revenue",
                            series=(ChartSeries(label="Revenue", value_key="revenue", color="#2563eb"),),
                            data=DataBinding("/metrics"),
                        ),
                        Chart(
                            id="revenue-line",
                            chart_type="line",
                            label_key="month",
                            series=(ChartSeries(label="Trend", value_key="revenue"),),
                            data=[{"month": "Jan", "revenue": 1200}],
                        ),
                        Chart(
                            id="revenue-pie",
                            chart_type="pie",
                            label_key="month",
                            series=(ChartSeries(label="Share", value_key="revenue"),),
                            data=DataBinding("/metrics"),
                        ),
                    ),
                ),
            ),
        ),
    )


def test_composite_surface_compiles_to_a2ui_messages_and_json() -> None:
    """Composite surface with all 9 components compiles to valid A2UI v1.0 messages and JSON."""
    surface = _build_composite_surface()
    messages = surface.to_a2ui_messages()

    assert len(messages) == 3
    assert messages[0].create_surface is not msgspec.UNSET
    assert messages[0].create_surface.surface_id == "orders-dashboard"
    assert messages[0].create_surface.catalog_id == A2UI_BASIC_CATALOG_ID
    assert messages[0].create_surface.send_data_model is True
    assert messages[1].update_components is not msgspec.UNSET
    assert messages[1].update_components.surface_id == "orders-dashboard"
    assert messages[2].update_data_model is not msgspec.UNSET
    assert messages[2].update_data_model.path == "/"
    assert messages[2].update_data_model.value["order"]["id"] == "ord-42"

    encoded_json = surface.to_a2ui_json()
    decoded = decode_a2ui_messages(encoded_json)
    assert decoded == messages

    components = {comp["id"]: comp for comp in messages[1].update_components.components}
    assert next(iter(components)) == "root-card"
    assert components["root-card"]["component"] == "Card"
    assert components["root-card"]["children"] == ["main-col"]
    assert components["root-card"]["subtitle"] == {"@path": "/summary"}

    assert components["main-col"]["component"] == "Column"
    assert components["main-col"]["children"] == [
        "heading",
        "action-row",
        "order-form",
        "orders-table",
        "revenue-bar",
        "revenue-line",
        "revenue-pie",
    ]
    assert components["action-row"]["component"] == "Row"
    assert components["action-row"]["children"] == ["refresh-btn", "track-btn"]

    assert components["refresh-btn"]["disabled"] == {"@path": "/ui/busy"}
    assert components["refresh-btn"]["action"] == {
        "@call": "callMcpTool",
        "catalogId": A2UI_MCP_CATALOG_ID,
        "args": {
            "name": "get_order",
            "arguments": {
                "order_id": {"@path": "/order/id"},
                "nested": [{"@path": "/order/total"}],
            },
            "targetDataPath": "/order",
        },
    }
    assert components["track-btn"]["action"] == {
        "event": {
            "name": "order.viewed",
            "context": {"order_id": {"@path": "/order/id"}},
        }
    }
    assert components["order-form"]["fields"] == [
        "field-text",
        "field-number",
        "field-email",
        "field-textarea",
        "field-select",
        "field-checkbox",
    ]
    assert components["order-form"]["action"] == {
        "@call": "callMcpTool",
        "catalogId": A2UI_MCP_CATALOG_ID,
        "args": {
            "name": "update_order",
            "arguments": {"order_id": {"@path": "/order/id"}},
        },
    }
    assert components["field-select"]["inputType"] == "select"
    assert components["field-select"]["options"] == ["low", "normal", "high"]
    assert components["field-text"]["value"] == {"@path": "/order/note"}
    assert components["orders-table"]["rows"] == {"@path": "/rows"}
    assert components["orders-table"]["columns"] == [
        {"key": "id", "label": "Order ID"},
        {"key": "status", "label": "Status"},
    ]
    assert components["revenue-bar"]["chartType"] == "bar"
    assert components["revenue-bar"]["series"] == [{"label": "Revenue", "valueKey": "revenue", "color": "#2563eb"}]
    assert components["revenue-line"]["chartType"] == "line"
    assert components["revenue-pie"]["chartType"] == "pie"


def test_static_layout_omits_data_model_and_supports_override() -> None:
    """to_a2ui_messages supports omitting updateDataModel or overriding data_model."""
    surface = _build_composite_surface()

    layout_only = surface.to_a2ui_messages(include_data_model=False)
    assert len(layout_only) == 2
    assert layout_only[0].create_surface is not msgspec.UNSET
    assert layout_only[1].update_components is not msgspec.UNSET

    decoded_layout = decode_a2ui_messages(surface.to_a2ui_json(include_data_model=False))
    assert len(decoded_layout) == 2

    overridden = surface.to_a2ui_messages(data_model={"count": 9})
    assert len(overridden) == 3
    assert overridden[2].update_data_model is not msgspec.UNSET
    assert overridden[2].update_data_model.value == {"count": 9}


def test_to_tool_result_per_call_update_and_embedded_layout() -> None:
    """to_tool_result supports per-call data updates and full embedded layout responses."""
    surface = UISurface(
        surface_id="s1",
        root=Text(id="count-label", text=DataBinding("/count"), variant="h2"),
        data_model={"count": 0},
    )

    per_call = surface.to_tool_result(
        text_fallback="Count is 5",
        data={"count": 5},
        include_layout=False,
        structured_content_surface_id="s1",
    )
    assert per_call.content == [{"type": "text", "text": "Count is 5"}]
    assert per_call.structured_content == {"count": 5}
    assert per_call.to_result()["structuredContent"] == {"count": 5}
    assert per_call.meta is not None
    per_call_a2ui = per_call.meta[A2UI_EXTENSION]
    assert per_call_a2ui["structuredContentSurfaceId"] == "s1"
    assert len(per_call_a2ui["messages"]) == 1
    assert "updateDataModel" in per_call_a2ui["messages"][0]
    assert per_call_a2ui["messages"][0]["updateDataModel"]["value"] == {"count": 5}

    empty_update = surface.to_tool_result(text_fallback="No data", include_layout=False)
    assert "structuredContent" not in empty_update.to_result()
    assert empty_update.meta is not None
    assert empty_update.meta[A2UI_EXTENSION]["messages"] == []

    full_embedded = surface.to_tool_result(
        text_fallback="Full layout",
        embed_resource_uri="a2ui://s1",
        include_layout=True,
    )
    assert "structuredContent" not in full_embedded.to_result()
    assert len(full_embedded.content) == 2
    assert full_embedded.content[1]["type"] == "resource"
    assert full_embedded.content[1]["resource"]["uri"] == "a2ui://s1"
    assert full_embedded.content[1]["resource"]["mimeType"] == A2UI_MIME_TYPE
    assert full_embedded.meta is not None
    assert len(full_embedded.meta[A2UI_EXTENSION]["messages"]) == 3


@pytest.mark.parametrize(
    ("chart_type",),
    [("bar",), ("line",), ("pie",)],
)
def test_chart_supports_all_chart_types(chart_type: Literal["bar", "line", "pie"]) -> None:
    """Chart compiles bar, line, and pie visualizations with static or bound data."""
    surface = UISurface(
        surface_id="chart-surface",
        root=Chart(
            id="c1",
            chart_type=chart_type,
            label_key="label",
            series=(ChartSeries(label="Value", value_key="val"),),
            data=[{"label": "A", "val": 10}],
        ),
    )
    components = surface.flatten_components()
    assert components == [
        {
            "id": "c1",
            "component": "Chart",
            "chartType": chart_type,
            "labelKey": "label",
            "series": [{"label": "Value", "valueKey": "val"}],
            "data": [{"label": "A", "val": 10}],
        }
    ]


@pytest.mark.parametrize(
    ("factory", "error_fragment"),
    [
        (lambda: DataBinding("no-slash"), "/"),
        (lambda: DataBinding(""), "/"),
        (lambda: CallMcpToolAction(name=""), "non-empty"),
        (lambda: CallMcpToolAction(name="   "), "non-empty"),
        (lambda: CallMcpToolAction(name="tool", target_data_path="no-slash"), "/"),
        (lambda: EventAction(name=""), "non-empty"),
        (lambda: EventAction(name="  "), "non-empty"),
        (lambda: Input(id="i1", name="", label="Name"), "Input.name"),
        (lambda: Input(id="i1", name="  ", label="Name"), "Input.name"),
        (lambda: Input(id="i1", name="kind", label="Kind", input_type="select", options=()), "option"),
        (lambda: Table(id="t1", columns=(), rows=[]), "TableColumn"),
        (
            lambda: Chart(id="c1", chart_type="bar", label_key="x", series=(), data=[]),
            "ChartSeries",
        ),
        (lambda: UISurface(surface_id="", root=Text(id="t1", text="ok")), "surface_id"),
        (lambda: UISurface(surface_id="  ", root=Text(id="t1", text="ok")), "surface_id"),
        (lambda: UISurface(surface_id="s1", root=Text(id="", text="ok")), "Text.id"),
        (lambda: UISurface(surface_id="s1", root=Text(id="  ", text="ok")), "Text.id"),
        (
            lambda: UISurface(
                surface_id="s1",
                root=Card(
                    id="card",
                    children=(
                        Column(
                            id="col",
                            children=(
                                Row(
                                    id="row",
                                    children=(
                                        Text(id="dup-id", text="a"),
                                        Button(
                                            id="dup-id",
                                            label="b",
                                            action=EventAction(name="click"),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            "dup-id",
        ),
        (
            lambda: UISurface(
                surface_id="s1",
                root=Card(
                    id="card",
                    children=(
                        Form(
                            id="shared-id",
                            fields=(Input(id="shared-id", name="field", label="Field"),),
                        ),
                    ),
                ),
            ),
            "shared-id",
        ),
    ],
)
def test_builder_validation_failures(factory: Callable[[], Any], error_fragment: str) -> None:
    """Invalid bindings, actions, leaf components, and surface trees raise ValueError."""
    with pytest.raises(ValueError, match=error_fragment):
        factory()


def test_builder_has_zero_pydantic_or_future_annotations() -> None:
    """litestar_mcp/mcp/ui/builder.py uses native msgspec without Pydantic or future annotations."""
    builder_path = Path("litestar_mcp/mcp/ui/builder.py")
    source = builder_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(builder_path))

    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules.add(node.module)

    assert "__future__" not in imported_modules
    assert not any(name == "pydantic" or name.startswith("pydantic.") for name in imported_modules)
    assert issubclass(UISurface, msgspec.Struct)
    assert issubclass(DataBinding, msgspec.Struct)

"""Native msgspec declarative UI surface builder compiling to A2UI v1.0 messages."""

import copy
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, Literal

import msgspec

from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_MCP_CATALOG_ID,
    A2UI_MIME_TYPE,
    A2UICreateSurface,
    A2UIMessage,
    A2UIUpdateComponents,
    A2UIUpdateDataModel,
    a2ui_tool_meta,
    a2ui_tool_result,
    encode_a2ui_messages,
    validate_a2ui_message,
)

if TYPE_CHECKING:
    from litestar_mcp.mcp.app import MCP
    from litestar_mcp.mcp.content import MCPToolResult
    from litestar_mcp.mcp.plugin import LitestarMCP

__all__ = (
    "Button",
    "CallMcpToolAction",
    "Card",
    "Chart",
    "ChartSeries",
    "Column",
    "DataBinding",
    "EventAction",
    "Form",
    "Input",
    "Row",
    "Table",
    "TableColumn",
    "Text",
    "UIAction",
    "UIComponent",
    "UISurface",
    "register_dual_ui_surface",
)


def _serialize_bound_value(value: Any) -> Any:
    if isinstance(value, DataBinding):
        return value.to_a2ui_dict()
    if isinstance(value, (CallMcpToolAction, EventAction)):
        return value.to_a2ui_dict()
    if isinstance(value, Mapping):
        return {key: _serialize_bound_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_bound_value(item) for item in value]
    return value


def _validate_json_pointer(path: object, *, label: str) -> None:
    if not isinstance(path, str) or not path.startswith("/"):
        msg = f"{label} must be an RFC 6901 JSON Pointer starting with '/', got {path!r}"
        raise ValueError(msg)


def _validate_non_empty(value: object, *, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        msg = f"{label} must be a non-empty string"
        raise ValueError(msg)


class DataBinding(msgspec.Struct, frozen=True):
    """RFC 6901 JSON Pointer binding resolved against the surface data model."""

    path: str
    """RFC 6901 JSON Pointer path starting with `'/'`."""

    def __post_init__(self) -> None:
        _validate_json_pointer(self.path, label="DataBinding.path")

    def to_a2ui_dict(self) -> dict[str, str]:
        """Serialize the binding to an A2UI `{"@path": ...}` reference."""
        return {"@path": self.path}


class CallMcpToolAction(msgspec.Struct, frozen=True):
    """A2UI v1.0 MCP catalog `callMcpTool` action descriptor."""

    name: str
    """Name of the MCP tool to invoke when the action fires."""
    arguments: dict[str, Any] = msgspec.field(default_factory=dict)
    """Arguments dictionary passed to the MCP tool, supporting nested `DataBinding` values."""
    target_data_path: str | None = None
    """Optional RFC 6901 JSON Pointer updated with the tool response."""

    def __post_init__(self) -> None:
        _validate_non_empty(self.name, label="CallMcpToolAction.name")
        if self.target_data_path is not None:
            _validate_json_pointer(self.target_data_path, label="CallMcpToolAction.target_data_path")

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize the action to an A2UI v1.0 `callMcpTool` invocation object."""
        args: dict[str, Any] = {
            "name": self.name,
            "arguments": _serialize_bound_value(self.arguments),
        }
        if self.target_data_path is not None:
            args["targetDataPath"] = self.target_data_path
        return {
            "@call": "callMcpTool",
            "catalogId": A2UI_MCP_CATALOG_ID,
            "args": args,
        }


class EventAction(msgspec.Struct, frozen=True):
    """A2UI v1.0 declarative host event action descriptor."""

    name: str
    """Event name dispatched to the A2UI host."""
    context: dict[str, Any] = msgspec.field(default_factory=dict)
    """Context dictionary emitted alongside the event, supporting nested `DataBinding` values."""

    def __post_init__(self) -> None:
        _validate_non_empty(self.name, label="EventAction.name")

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize the action to an A2UI v1.0 `{"event": ...}` object."""
        return {
            "event": {
                "name": self.name,
                "context": _serialize_bound_value(self.context),
            }
        }


UIAction = CallMcpToolAction | EventAction


class Text(msgspec.Struct, frozen=True, kw_only=True):
    """Text display component."""

    id: str
    """Unique component identifier within the surface."""
    text: str | DataBinding
    """Literal text or `DataBinding` rendered by the component."""
    variant: Literal["h1", "h2", "h3", "body", "caption", "code"] = "body"
    """Typography variant controlling text hierarchy and styling."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        return {
            "id": self.id,
            "component": "Text",
            "text": _serialize_bound_value(self.text),
            "variant": self.variant,
        }


class Button(msgspec.Struct, frozen=True, kw_only=True):
    """Interactive button component bound to an A2UI action."""

    id: str
    """Unique component identifier within the surface."""
    label: str | DataBinding
    """Literal label text or `DataBinding` displayed inside the button."""
    action: CallMcpToolAction | EventAction
    """Action triggered when the button is activated."""
    variant: Literal["primary", "secondary", "danger"] = "primary"
    """Visual emphasis variant for the button."""
    disabled: bool | DataBinding = False
    """Static boolean or `DataBinding` controlling whether the button is disabled."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        return {
            "id": self.id,
            "component": "Button",
            "label": _serialize_bound_value(self.label),
            "action": self.action.to_a2ui_dict(),
            "variant": self.variant,
            "disabled": _serialize_bound_value(self.disabled),
        }


class Input(msgspec.Struct, frozen=True, kw_only=True):
    """Form input control component."""

    id: str
    """Unique component identifier within the surface."""
    name: str
    """Field submission key emitted in form or tool payloads."""
    label: str | DataBinding
    """Literal label text or `DataBinding` describing the input."""
    input_type: Literal["text", "number", "email", "textarea", "select", "checkbox"] = "text"
    """HTML/A2UI input control type."""
    value: str | int | float | bool | DataBinding | None = None
    """Optional initial literal value or `DataBinding`."""
    placeholder: str | None = None
    """Optional placeholder hint displayed when the control is empty."""
    required: bool = False
    """Whether the control requires a value before submission."""
    options: tuple[str, ...] = ()
    """Allowed option values when `input_type` is `'select'`."""

    def __post_init__(self) -> None:
        _validate_non_empty(self.name, label="Input.name")
        if self.input_type == "select" and not self.options:
            msg = "Input with input_type='select' requires at least one option"
            raise ValueError(msg)

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        payload: dict[str, Any] = {
            "id": self.id,
            "component": "Input",
            "name": self.name,
            "label": _serialize_bound_value(self.label),
            "inputType": self.input_type,
            "required": self.required,
        }
        if self.value is not None:
            payload["value"] = _serialize_bound_value(self.value)
        if self.placeholder is not None:
            payload["placeholder"] = self.placeholder
        if self.options:
            payload["options"] = list(self.options)
        return payload


class Form(msgspec.Struct, frozen=True, kw_only=True):
    """Form container component grouping `Input` controls and an optional submit action."""

    id: str
    """Unique component identifier within the surface."""
    fields: tuple[Input, ...]
    """Ordered tuple of `Input` child components rendered inside the form."""
    submit_label: str = "Submit"
    """Label text displayed on the form submit button."""
    action: CallMcpToolAction | EventAction | None = None
    """Optional action dispatched when the form is submitted."""
    title: str | DataBinding | None = None
    """Optional literal title or `DataBinding` displayed above the form."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        payload: dict[str, Any] = {
            "id": self.id,
            "component": "Form",
            "fields": [field.id for field in self.fields],
            "submitLabel": self.submit_label,
        }
        if self.action is not None:
            payload["action"] = self.action.to_a2ui_dict()
        if self.title is not None:
            payload["title"] = _serialize_bound_value(self.title)
        return payload


class TableColumn(msgspec.Struct, frozen=True, kw_only=True):
    """Column definition for a `Table` component."""

    key: str
    """Row dictionary key rendered in this column."""
    label: str
    """Human-readable column header label."""

    def to_a2ui_dict(self) -> dict[str, str]:
        """Serialize this column definition to an A2UI dictionary."""
        return {"key": self.key, "label": self.label}


class Table(msgspec.Struct, frozen=True, kw_only=True):
    """Tabular data display component."""

    id: str
    """Unique component identifier within the surface."""
    columns: tuple[TableColumn, ...]
    """Ordered column definitions rendered by the table."""
    rows: list[dict[str, Any]] | DataBinding
    """Static row records or `DataBinding` resolving to an array of row objects."""
    caption: str | DataBinding | None = None
    """Optional literal caption or `DataBinding` describing the table."""

    def __post_init__(self) -> None:
        if not self.columns:
            msg = "Table.columns must contain at least one TableColumn"
            raise ValueError(msg)

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        payload: dict[str, Any] = {
            "id": self.id,
            "component": "Table",
            "columns": [column.to_a2ui_dict() for column in self.columns],
            "rows": _serialize_bound_value(self.rows),
        }
        if self.caption is not None:
            payload["caption"] = _serialize_bound_value(self.caption)
        return payload


class ChartSeries(msgspec.Struct, frozen=True, kw_only=True):
    """Data series descriptor for a `Chart` component."""

    label: str
    """Display label for the plotted data series."""
    value_key: str
    """Numeric property key read from each chart data record."""
    color: str | None = None
    """Optional CSS color token or hex code assigned to the series."""

    def to_a2ui_dict(self) -> dict[str, str]:
        """Serialize this series definition to an A2UI dictionary."""
        payload: dict[str, str] = {
            "label": self.label,
            "valueKey": self.value_key,
        }
        if self.color is not None:
            payload["color"] = self.color
        return payload


class Chart(msgspec.Struct, frozen=True, kw_only=True):
    """Data visualization chart component (`bar`, `line`, or `pie`)."""

    id: str
    """Unique component identifier within the surface."""
    chart_type: Literal["bar", "line", "pie"]
    """Chart visualization kind."""
    label_key: str
    """Property key providing category or axis labels in each data record."""
    series: tuple[ChartSeries, ...]
    """Ordered tuple of series descriptors plotted by the chart."""
    data: list[dict[str, Any]] | DataBinding
    """Static data records or `DataBinding` resolving to an array of records."""
    title: str | DataBinding | None = None
    """Optional literal chart title or `DataBinding`."""

    def __post_init__(self) -> None:
        if not self.series:
            msg = "Chart.series must contain at least one ChartSeries"
            raise ValueError(msg)

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        payload: dict[str, Any] = {
            "id": self.id,
            "component": "Chart",
            "chartType": self.chart_type,
            "labelKey": self.label_key,
            "series": [item.to_a2ui_dict() for item in self.series],
            "data": _serialize_bound_value(self.data),
        }
        if self.title is not None:
            payload["title"] = _serialize_bound_value(self.title)
        return payload


class Row(msgspec.Struct, frozen=True, kw_only=True):
    """Horizontal flex layout container."""

    id: str
    """Unique component identifier within the surface."""
    children: "tuple[UIComponent, ...]" = ()
    """Ordered child components laid out horizontally."""
    gap: int = 12
    """Spacing in pixels between child components."""
    align: Literal["start", "center", "end", "stretch"] = "stretch"
    """Cross-axis alignment of child components."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        return {
            "id": self.id,
            "component": "Row",
            "children": [child.id for child in self.children],
            "gap": self.gap,
            "align": self.align,
        }


class Column(msgspec.Struct, frozen=True, kw_only=True):
    """Vertical flex layout container."""

    id: str
    """Unique component identifier within the surface."""
    children: "tuple[UIComponent, ...]" = ()
    """Ordered child components stacked vertically."""
    gap: int = 12
    """Spacing in pixels between child components."""
    align: Literal["start", "center", "end", "stretch"] = "stretch"
    """Cross-axis alignment of child components."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        return {
            "id": self.id,
            "component": "Column",
            "children": [child.id for child in self.children],
            "gap": self.gap,
            "align": self.align,
        }


class Card(msgspec.Struct, frozen=True, kw_only=True):
    """Elevated surface container with optional title, subtitle, and nested children."""

    id: str
    """Unique component identifier within the surface."""
    children: "tuple[UIComponent, ...]" = ()
    """Ordered child components rendered inside the card body."""
    title: str | DataBinding | None = None
    """Optional literal title or `DataBinding` rendered in the card header."""
    subtitle: str | DataBinding | None = None
    """Optional literal subtitle or `DataBinding` rendered beneath the title."""

    def to_a2ui_dict(self) -> dict[str, Any]:
        """Serialize this component into an A2UI v1.0 component dictionary."""
        payload: dict[str, Any] = {
            "id": self.id,
            "component": "Card",
            "children": [child.id for child in self.children],
        }
        if self.title is not None:
            payload["title"] = _serialize_bound_value(self.title)
        if self.subtitle is not None:
            payload["subtitle"] = _serialize_bound_value(self.subtitle)
        return payload


UIComponent = Card | Column | Row | Text | Button | Form | Input | Table | Chart


def _iter_components(component: UIComponent) -> Iterator[UIComponent]:
    yield component
    if isinstance(component, (Card, Column, Row)):
        for child in component.children:
            yield from _iter_components(child)
    elif isinstance(component, Form):
        for field in component.fields:
            yield from _iter_components(field)


class UISurface(msgspec.Struct, frozen=True):
    """Declarative generative UI surface compiling to A2UI v1.0 messages and SEP-1865 HTML."""

    surface_id: str
    """Unique A2UI surface identifier bound to this layout."""
    root: UIComponent
    """Root component node of the declarative layout tree."""
    title: str | None = None
    """Optional human-readable document title used for HTML fallbacks and resource metadata."""
    catalog_id: str = A2UI_BASIC_CATALOG_ID
    """Target A2UI v1.0 component catalog URI."""
    data_model: dict[str, Any] | None = None
    """Optional initial data model dictionary bound to `@path` pointers."""
    send_data_model: bool = False
    """Whether the renderer should automatically synchronize `rendererDataModel` back to the server."""

    def __post_init__(self) -> None:
        _validate_non_empty(self.surface_id, label="UISurface.surface_id")
        _validate_non_empty(self.catalog_id, label="UISurface.catalog_id")
        seen_ids: set[str] = set()
        for component in _iter_components(self.root):
            _validate_non_empty(component.id, label=f"{type(component).__name__}.id")
            if component.id in seen_ids:
                msg = f"Duplicate component id {component.id!r} in UISurface {self.surface_id!r}"
                raise ValueError(msg)
            seen_ids.add(component.id)
            if isinstance(component, Input):
                _validate_non_empty(component.name, label="Input.name")
                if component.input_type == "select" and not component.options:
                    msg = "Input with input_type='select' requires at least one option"
                    raise ValueError(msg)
            elif isinstance(component, Table) and not component.columns:
                msg = "Table.columns must contain at least one TableColumn"
                raise ValueError(msg)
            elif isinstance(component, Chart) and not component.series:
                msg = "Chart.series must contain at least one ChartSeries"
                raise ValueError(msg)

    def flatten_components(self) -> list[dict[str, Any]]:
        """Walk the component tree in pre-order and emit flat A2UI v1.0 component dicts.

        Returns:
            Flat adjacency list of A2UI v1.0 component dictionaries.
        """
        return [component.to_a2ui_dict() for component in _iter_components(self.root)]

    def to_a2ui_messages(
        self,
        *,
        include_data_model: bool = True,
        data_model: dict[str, Any] | None = None,
    ) -> list[A2UIMessage]:
        """Compile this surface into validated A2UI v1.0 message envelopes.

        Args:
            include_data_model: Whether to emit an `updateDataModel` message when data is present.
            data_model: Optional per-call data model overriding `self.data_model`.

        Returns:
            Validated list of A2UI v1.0 message envelopes.
        """
        messages: list[A2UIMessage] = [
            validate_a2ui_message(
                A2UIMessage(
                    create_surface=A2UICreateSurface(
                        surface_id=self.surface_id,
                        catalog_id=self.catalog_id,
                        send_data_model=self.send_data_model,
                    )
                )
            ),
            validate_a2ui_message(
                A2UIMessage(
                    update_components=A2UIUpdateComponents(
                        surface_id=self.surface_id,
                        components=self.flatten_components(),
                    )
                )
            ),
        ]
        effective_data = data_model if data_model is not None else self.data_model
        if include_data_model and effective_data is not None:
            messages.append(
                validate_a2ui_message(
                    A2UIMessage(
                        update_data_model=A2UIUpdateDataModel(
                            surface_id=self.surface_id,
                            path="/",
                            value=copy.deepcopy(dict(effective_data)),
                        )
                    )
                )
            )
        return messages

    def to_a2ui_json(
        self,
        *,
        include_data_model: bool = True,
        data_model: dict[str, Any] | None = None,
    ) -> str:
        """Encode the compiled A2UI v1.0 messages as a UTF-8 JSON array string.

        Args:
            include_data_model: Whether to include `updateDataModel` when data is present.
            data_model: Optional per-call data model overriding `self.data_model`.

        Returns:
            UTF-8 JSON array string representing the A2UI v1.0 messages.
        """
        return encode_a2ui_messages(
            self.to_a2ui_messages(include_data_model=include_data_model, data_model=data_model)
        ).decode("utf-8")

    def to_tool_result(
        self,
        *,
        text_fallback: str,
        data: dict[str, Any] | None = None,
        embed_resource_uri: str | None = None,
        include_layout: bool = True,
        structured_content_surface_id: str | None = None,
    ) -> "MCPToolResult":
        """Build an `MCPToolResult` carrying A2UI messages, fallback text, and optional structured data.

        Args:
            text_fallback: Plain text fallback block for non-UI callers.
            data: Optional per-call data payload emitted as `structuredContent` and `updateDataModel`.
            embed_resource_uri: Optional `a2ui://` URI emitted as an embedded resource block.
            include_layout: Whether to include `createSurface` and `updateComponents` layout messages.
            structured_content_surface_id: Optional surface ID bound to root `structuredContent`.

        Returns:
            Configured `MCPToolResult` ready for MCP serialization.
        """
        if include_layout:
            messages: list[A2UIMessage] | tuple[A2UIMessage, ...] = self.to_a2ui_messages(
                include_data_model=data is not None or self.data_model is not None,
                data_model=data,
            )
        elif data is not None:
            messages = [
                validate_a2ui_message(
                    A2UIMessage(
                        update_data_model=A2UIUpdateDataModel(
                            surface_id=self.surface_id,
                            path="/",
                            value=copy.deepcopy(dict(data)),
                        )
                    )
                )
            ]
        else:
            messages = ()

        return a2ui_tool_result(
            messages,
            text_fallback=text_fallback,
            structured_content=data,
            structured_content_surface_id=structured_content_surface_id,
            embed_resource_uri=embed_resource_uri,
        )

    def to_mcp_app_html(self, *, initial_data: "dict[str, Any] | None" = None) -> "str":
        """Compile this surface into a self-contained SEP-1865 MCP Apps HTML document.

        Args:
            initial_data: Optional initial data model overriding `self.data_model`.

        Returns:
            Complete, XSS-safe HTML5 document string (`text/html;profile=mcp-app`).
        """
        from litestar_mcp.mcp.ui._html import render_mcp_app_html

        return render_mcp_app_html(self, initial_data=initial_data)


def _validate_static_ui_uri(uri: "str", *, expected_scheme: "str", label: "str") -> "None":
    if (
        not isinstance(uri, str)
        or not uri.startswith(expected_scheme)
        or len(uri) <= len(expected_scheme)
        or "{" in uri
        or "}" in uri
    ):
        msg = f"{label} must be a static URI starting with {expected_scheme!r}, got {uri!r}"
        raise ValueError(msg)


def register_dual_ui_surface(
    target: "LitestarMCP | MCP",
    surface: "UISurface",
    *,
    a2ui_uri: "str | None" = None,
    mcp_app_uri: "str | None" = None,
    include_data_model: "bool" = False,
) -> "dict[str, Any]":
    """Register both `a2ui://` and SEP-1865 `ui://` resources for `surface` and return dual `_meta`.

    Args:
        target: Target `LitestarMCP` plugin or standalone `MCP` application.
        surface: Declarative `UISurface` exposed as both `application/a2ui+json` and
            `text/html;profile=mcp-app` resources.
        a2ui_uri: Optional static `a2ui://` URI overriding `f"a2ui://{surface.surface_id}"`.
        mcp_app_uri: Optional static `ui://` URI overriding `f"ui://{surface.surface_id}.html"`.
        include_data_model: Whether the static `a2ui://` resource embeds `surface.data_model`.

    Returns:
        Tool `_meta` mapping combining `org.a2ui/ui` and `ui` linkage ready for `@mcp_tool` or `@mcp.tool`.

    Raises:
        TypeError: When `target` is neither `LitestarMCP` nor `MCP`, or `surface` is not a `UISurface`.
        ValueError: When `a2ui_uri` or `mcp_app_uri` has an invalid scheme or contains template braces.
    """
    from litestar import Response, get

    from litestar_mcp.mcp.app import MCP, _standalone_resource_internal_path
    from litestar_mcp.mcp.config import UI_MIME_TYPE
    from litestar_mcp.mcp.executor import require_internal_dispatch
    from litestar_mcp.mcp.plugin import LitestarMCP

    raw_target: Any = target
    if isinstance(raw_target, MCP):
        plugin = raw_target.plugin
    elif isinstance(raw_target, LitestarMCP):
        plugin = raw_target
    else:
        msg = f"Expected LitestarMCP or MCP target, got {type(raw_target).__name__}"
        raise TypeError(msg)

    raw_surface: Any = surface
    if not isinstance(raw_surface, UISurface):
        msg = f"Expected UISurface instance, got {type(raw_surface).__name__}"
        raise TypeError(msg)

    resolved_a2ui_uri = a2ui_uri if a2ui_uri is not None else f"a2ui://{surface.surface_id}"
    resolved_ui_uri = mcp_app_uri if mcp_app_uri is not None else f"ui://{surface.surface_id}.html"
    _validate_static_ui_uri(resolved_a2ui_uri, expected_scheme="a2ui://", label="a2ui_uri")
    _validate_static_ui_uri(resolved_ui_uri, expected_scheme="ui://", label="mcp_app_uri")

    opt_keys = plugin.config.opt_keys
    base_path = plugin.config.base_path
    description = surface.title or surface.surface_id

    a2ui_name = f"{surface.surface_id}_a2ui"
    a2ui_path = _standalone_resource_internal_path(base_path, resolved_a2ui_uri, a2ui_name)

    @get(
        path=a2ui_path,
        guards=[require_internal_dispatch],
        include_in_schema=False,
        sync_to_thread=False,
        opt={
            opt_keys.resource: a2ui_name,
            opt_keys.resource_uri: resolved_a2ui_uri,
            opt_keys.resource_mime_type: A2UI_MIME_TYPE,
            opt_keys.resource_description: description,
        },
    )
    def serve_a2ui_surface() -> Response[str]:
        return Response(
            content=surface.to_a2ui_json(include_data_model=include_data_model),
            media_type=A2UI_MIME_TYPE,
        )

    mcp_app_name = f"{surface.surface_id}_mcp_app"
    mcp_app_path = _standalone_resource_internal_path(base_path, resolved_ui_uri, mcp_app_name)

    @get(
        path=mcp_app_path,
        guards=[require_internal_dispatch],
        include_in_schema=False,
        sync_to_thread=False,
        opt={
            opt_keys.resource: mcp_app_name,
            opt_keys.resource_uri: resolved_ui_uri,
            opt_keys.resource_mime_type: UI_MIME_TYPE,
            opt_keys.resource_description: description,
        },
    )
    def serve_mcp_app_surface() -> Response[str]:
        return Response(
            content=surface.to_mcp_app_html(),
            media_type=UI_MIME_TYPE,
        )

    plugin.register_dynamic_handler(serve_a2ui_surface)
    plugin.register_dynamic_handler(serve_mcp_app_surface)

    return a2ui_tool_meta(
        resource_uri=resolved_a2ui_uri,
        mcp_app_resource_uri=resolved_ui_uri,
        structured_content_surface_id=surface.surface_id,
    )

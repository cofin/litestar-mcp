"""Generative UI extensions, A2UI v1.0 wire models, and dual UI helpers."""

import importlib
from typing import TYPE_CHECKING, Any

from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_EXTENSION,
    A2UI_MCP_CATALOG_ID,
    A2UI_MIME_TYPE,
    A2UI_PROTOCOL_VERSION,
    A2UI_RENDERER_DATA_MODEL_META_KEY,
    A2UI_RESERVED_TOOLS,
    A2UI_URI_SCHEME,
    A2UIAgentFunctionResponse,
    A2UICallRendererFunction,
    A2UIConfig,
    A2UICreateSurface,
    A2UIDeleteSurface,
    A2UIMessage,
    A2UIReservedToolHandler,
    A2UIUpdateComponents,
    A2UIUpdateDataModel,
    a2ui_reserved_tool_meta,
    a2ui_reserved_tool_schemas,
    a2ui_tool_meta,
    a2ui_tool_result,
    decode_a2ui_messages,
    encode_a2ui_messages,
    extract_a2ui_renderer_capabilities,
    extract_a2ui_renderer_data_model,
    normalize_a2ui_config,
    validate_a2ui_message,
)

if TYPE_CHECKING:
    from litestar_mcp.mcp.ui.aistudio import (
        AIStudioExportConfig as AIStudioExportConfig,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        AIStudioExportResult as AIStudioExportResult,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        AIStudioExportSpec as AIStudioExportSpec,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        AIStudioSurfaceLink as AIStudioSurfaceLink,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        export_aistudio_project as export_aistudio_project,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        inspect_app_for_aistudio as inspect_app_for_aistudio,
    )
    from litestar_mcp.mcp.ui.aistudio import (
        render_aistudio_files as render_aistudio_files,
    )
    from litestar_mcp.mcp.ui.builder import (
        Button as Button,
    )
    from litestar_mcp.mcp.ui.builder import (
        CallMcpToolAction as CallMcpToolAction,
    )
    from litestar_mcp.mcp.ui.builder import (
        Card as Card,
    )
    from litestar_mcp.mcp.ui.builder import (
        Chart as Chart,
    )
    from litestar_mcp.mcp.ui.builder import (
        ChartSeries as ChartSeries,
    )
    from litestar_mcp.mcp.ui.builder import (
        Column as Column,
    )
    from litestar_mcp.mcp.ui.builder import (
        DataBinding as DataBinding,
    )
    from litestar_mcp.mcp.ui.builder import (
        EventAction as EventAction,
    )
    from litestar_mcp.mcp.ui.builder import (
        Form as Form,
    )
    from litestar_mcp.mcp.ui.builder import (
        Input as Input,
    )
    from litestar_mcp.mcp.ui.builder import (
        Row as Row,
    )
    from litestar_mcp.mcp.ui.builder import (
        Table as Table,
    )
    from litestar_mcp.mcp.ui.builder import (
        TableColumn as TableColumn,
    )
    from litestar_mcp.mcp.ui.builder import (
        Text as Text,
    )
    from litestar_mcp.mcp.ui.builder import (
        UIAction as UIAction,
    )
    from litestar_mcp.mcp.ui.builder import (
        UIComponent as UIComponent,
    )
    from litestar_mcp.mcp.ui.builder import (
        UISurface as UISurface,
    )
    from litestar_mcp.mcp.ui.builder import (
        register_dual_ui_surface as register_dual_ui_surface,
    )

__all__ = (
    "A2UI_BASIC_CATALOG_ID",
    "A2UI_EXTENSION",
    "A2UI_MCP_CATALOG_ID",
    "A2UI_MIME_TYPE",
    "A2UI_PROTOCOL_VERSION",
    "A2UI_RENDERER_DATA_MODEL_META_KEY",
    "A2UI_RESERVED_TOOLS",
    "A2UI_URI_SCHEME",
    "A2UIAgentFunctionResponse",
    "A2UICallRendererFunction",
    "A2UIConfig",
    "A2UICreateSurface",
    "A2UIDeleteSurface",
    "A2UIMessage",
    "A2UIReservedToolHandler",
    "A2UIUpdateComponents",
    "A2UIUpdateDataModel",
    "AIStudioExportConfig",
    "AIStudioExportResult",
    "AIStudioExportSpec",
    "AIStudioSurfaceLink",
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
    "a2ui_reserved_tool_meta",
    "a2ui_reserved_tool_schemas",
    "a2ui_tool_meta",
    "a2ui_tool_result",
    "decode_a2ui_messages",
    "encode_a2ui_messages",
    "export_aistudio_project",
    "extract_a2ui_renderer_capabilities",
    "extract_a2ui_renderer_data_model",
    "inspect_app_for_aistudio",
    "normalize_a2ui_config",
    "register_dual_ui_surface",
    "render_aistudio_files",
    "validate_a2ui_message",
)

_EXPORT_MODULE_MAP: dict[str, str] = {
    "AIStudioExportConfig": "litestar_mcp.mcp.ui.aistudio",
    "AIStudioExportResult": "litestar_mcp.mcp.ui.aistudio",
    "AIStudioExportSpec": "litestar_mcp.mcp.ui.aistudio",
    "AIStudioSurfaceLink": "litestar_mcp.mcp.ui.aistudio",
    "export_aistudio_project": "litestar_mcp.mcp.ui.aistudio",
    "inspect_app_for_aistudio": "litestar_mcp.mcp.ui.aistudio",
    "render_aistudio_files": "litestar_mcp.mcp.ui.aistudio",
    "Button": "litestar_mcp.mcp.ui.builder",
    "CallMcpToolAction": "litestar_mcp.mcp.ui.builder",
    "Card": "litestar_mcp.mcp.ui.builder",
    "Chart": "litestar_mcp.mcp.ui.builder",
    "ChartSeries": "litestar_mcp.mcp.ui.builder",
    "Column": "litestar_mcp.mcp.ui.builder",
    "DataBinding": "litestar_mcp.mcp.ui.builder",
    "EventAction": "litestar_mcp.mcp.ui.builder",
    "Form": "litestar_mcp.mcp.ui.builder",
    "Input": "litestar_mcp.mcp.ui.builder",
    "Row": "litestar_mcp.mcp.ui.builder",
    "Table": "litestar_mcp.mcp.ui.builder",
    "TableColumn": "litestar_mcp.mcp.ui.builder",
    "Text": "litestar_mcp.mcp.ui.builder",
    "UIAction": "litestar_mcp.mcp.ui.builder",
    "UIComponent": "litestar_mcp.mcp.ui.builder",
    "UISurface": "litestar_mcp.mcp.ui.builder",
    "register_dual_ui_surface": "litestar_mcp.mcp.ui.builder",
}


def __getattr__(name: str) -> Any:
    module_path = _EXPORT_MODULE_MAP.get(name)
    if module_path is not None:
        module = importlib.import_module(module_path)
        return getattr(module, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})

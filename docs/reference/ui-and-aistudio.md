---
title: Generative UI (A2UI) & AI Studio Export API
---

# Generative UI (A2UI) & AI Studio Export API

API reference for the A2UI v1.0 MCP extension (`A2UIConfig`, `A2UIMessage`, `a2ui_tool_meta`, `a2ui_tool_result`), the declarative dual-surface UI builder (`UISurface`, `DataBinding`, `CallMcpToolAction`, `register_dual_ui_surface`), the Google AI Studio Build project exporter (`AIStudioExportConfig`, `AIStudioExportSpec`, `AIStudioExportResult`, `export_aistudio_project`), and the A2UI v1.0 A2A extension helpers (`A2AA2UIConfig`, `attach_a2ui_extension`, `encode_a2ui_data_part`, `decode_a2ui_data_part`).

For architectural guidance, protocol negotiation rules, and the AI Studio Build workflow, see [Generative UI (A2UI v1.0) & AI Studio Build Export](../learn/generative-ui-and-aistudio.md), [A2A 1.0, Protocol Bridges & Transports API](a2a-and-bridges.md), and [CLI Reference](cli.md).

## A2UI v1.0 MCP Extension

::: litestar_mcp.mcp.ui.a2ui.A2UIConfig

::: litestar_mcp.mcp.ui.a2ui.A2UIMessage

::: litestar_mcp.mcp.ui.a2ui.a2ui_tool_meta

::: litestar_mcp.mcp.ui.a2ui.a2ui_tool_result

## Declarative Dual UI Surface Builder

::: litestar_mcp.mcp.ui.builder.UISurface

::: litestar_mcp.mcp.ui.builder.DataBinding

::: litestar_mcp.mcp.ui.builder.CallMcpToolAction

::: litestar_mcp.mcp.ui.builder.register_dual_ui_surface

## Google AI Studio Build Exporter

::: litestar_mcp.mcp.ui.aistudio.AIStudioExportConfig

::: litestar_mcp.mcp.ui.aistudio.AIStudioExportSpec

::: litestar_mcp.mcp.ui.aistudio.AIStudioExportResult

::: litestar_mcp.mcp.ui.aistudio.export_aistudio_project

## A2UI v1.0 A2A Extension

::: litestar_mcp.a2a.a2ui.A2AA2UIConfig

::: litestar_mcp.a2a.a2ui.attach_a2ui_extension

::: litestar_mcp.a2a.a2ui.encode_a2ui_data_part

::: litestar_mcp.a2a.a2ui.decode_a2ui_data_part

---
title: Primitives & Registry API
---

# Primitives & Registry API

API reference for MCP decorators (`@mcp_tool`, `@mcp_resource`, `@mcp_prompt`, including `output_schema`, `title`, `icons`, `meta`, and `classify_resource_uri` URI classification), request-optional `SkillCatalog` (`notify_list_changed`) and `filter_skills`, the `Registry` (`notify_resources_list_changed`, `notify_skills_list_changed`), and `MCPRequestContext` (`meta`, `log`, `ui_capabilities`, `session_id`). For class-based controllers, `SkillSource`, `FilesystemSkillSource`, `Skill`, `SkillFile`, `MCPToolResult`, `MCPResourceLink`, `MCPBlobResource`, `MCPInputRequiredResult`, and `get_mcp_request_context`, see [Controllers, Skills & Content API](skills.md); for `MCPHandlerService`, see [Standalone MCP, Request State & Runtime API](request-state-and-sessions.md); for `validate_tool_descriptions` and internal ASGI execution exceptions, see [Core Primitives & Observability API](core-and-observability.md).

For usage guides, see [Marking Routes & Decorators](../learn/marking-routes.md), [Tools & Annotations](../learn/tools.md), [Resources & URI Templates](../learn/resources.md), [Prompts & PromptController](../learn/prompts.md), and [Agent Skills (SEP-2640)](../learn/skills.md).

## Route & Function Decorators

::: litestar_mcp.utils.mcp_tool

::: litestar_mcp.utils.mcp_resource

::: litestar_mcp.utils.mcp_prompt

::: litestar_mcp.utils.classify_resource_uri

## Skill Catalog & Filtering

::: litestar_mcp.mcp.skills.SkillCatalog

::: litestar_mcp.mcp.skills.filter_skills

## Discovery Registry

::: litestar_mcp.mcp.registry.Registry

## Request Context

::: litestar_mcp.mcp.service.MCPRequestContext

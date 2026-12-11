---
title: Controllers, Skills & Content API
---

# Controllers, Skills & Content API

API reference for class-based `PromptController` and `SkillController` routers, Agent Skills (`SkillSource`, `FilesystemSkillSource`, `Skill`, `SkillFile` metadata, `SkillIntegrityError`), structured content return types (`MCPToolResult`, `MCPResourceLink`, `MCPBlobResource`, `MCPInputRequiredResult`), registry descriptor records (`ResourceTemplate`, `PromptRegistration`), and `get_mcp_request_context`. For `@mcp_tool`, `@mcp_resource`, `@mcp_prompt`, `SkillCatalog`, `filter_skills`, `Registry`, and `MCPRequestContext`, see [Primitives & Registry API](primitives-and-skills.md).

For usage guides, see [Prompts & PromptController](../learn/prompts.md) and [Agent Skills (SEP-2640)](../learn/skills.md).

## Class-Based Controllers

::: litestar_mcp.mcp.prompt_controller.PromptController

::: litestar_mcp.mcp.prompt_controller.prompt

::: litestar_mcp.mcp.content.PromptMessage

::: litestar_mcp.mcp.skill_controller.SkillController

## Agent Skills Models & Sources

::: litestar_mcp.mcp.skills.SkillSource

::: litestar_mcp.mcp.skills.FilesystemSkillSource

::: litestar_mcp.mcp.skills.Skill

::: litestar_mcp.mcp.skills.SkillFile

::: litestar_mcp.mcp.skills.SkillIntegrityError

## Content Blocks & Return Helpers

::: litestar_mcp.mcp.content.MCPToolResult

::: litestar_mcp.mcp.content.MCPResourceLink

::: litestar_mcp.mcp.content.MCPBlobResource

::: litestar_mcp.mcp.content.MCPInputRequiredResult

## Registry Entries & Context Lookup

::: litestar_mcp.mcp.registry.ResourceTemplate

::: litestar_mcp.mcp.registry.PromptRegistration

::: litestar_mcp.mcp.service.get_mcp_request_context

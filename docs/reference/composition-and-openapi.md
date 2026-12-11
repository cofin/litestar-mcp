---
title: Composition, Transforms, Proxy & OpenAPI API
---

# Composition, Transforms, Proxy & OpenAPI API

API reference for fail-closed outbound URL SSRF protection (`OutboundURLPolicy`, `URLPolicyError`), immutable MCP primitive descriptors (`ToolDescriptor`, `ResourceDescriptor`, `ResourceTemplateDescriptor`, `PromptDescriptor`), layered server providers (`Provider`, `ScopedProvider`, `LocalProvider`, `MountedServerProvider`, `ProxyProvider`), request-scoped reversible transforms (`PipelineCatalog`, `Transform`, `BaseTransform`, `Namespace`, `ToolTransform`, `Visibility`, `VersionFilter`), AST-sandboxed `CodeMode` (`CodeModeConfig`, `CodeModeError`, `CodeMode`), fail-closed remote MCP proxying (`HeaderForwardingPolicy`, `ProxyConfig`, `create_proxy`), and OpenAPI 3.x tool import (`OpenAPIImportConfig`, `OpenAPIProvider`, `import_openapi`).

For related server configuration, primitives, and outbound client APIs, see [Plugin & Configuration API](plugin-and-config.md), [Primitives, Controllers & Skills API](primitives-and-skills.md), [Multi-Transport MCP Clients & Client OAuth API](multi-transport-clients.md), and [Configuration & Route Filtering](../learn/configuration.md).

## Outbound URL Policy

::: litestar_mcp.mcp._network.OutboundURLPolicy

::: litestar_mcp.mcp._network.URLPolicyError

## Primitive Descriptors

::: litestar_mcp.mcp.providers.ToolDescriptor

::: litestar_mcp.mcp.providers.ResourceDescriptor

::: litestar_mcp.mcp.providers.ResourceTemplateDescriptor

::: litestar_mcp.mcp.providers.PromptDescriptor

## Providers

Concrete provider classes below implement the `Provider` protocol (`list_tools`, `call_tool`, `list_resources`, `list_resource_templates`, `read_resource`, `list_prompts`, and `get_prompt`); only class-specific attributes and lifecycle methods are repeated on each concrete implementation.

::: litestar_mcp.mcp.providers.Provider

::: litestar_mcp.mcp.providers.ScopedProvider
    options:
      members:
        - name
        - provider
        - transforms
        - close

::: litestar_mcp.mcp.providers.LocalProvider
    options:
      members:
        - name

::: litestar_mcp.mcp.providers.MountedServerProvider
    options:
      members:
        - name
        - server
        - close

::: litestar_mcp.mcp.providers.ProxyProvider
    options:
      members:
        - name
        - close

## Transform Pipeline

Concrete transforms below inherit pass-through hooks from `BaseTransform` and implement the `Transform` protocol (`transform_tools`, `transform_tool_call`, `transform_resources`, `transform_resource_templates`, `transform_resource_read`, `transform_prompts`, and `transform_prompt_get`).

::: litestar_mcp.mcp.transforms.PipelineCatalog

::: litestar_mcp.mcp.transforms.Transform

::: litestar_mcp.mcp.transforms.BaseTransform
    options:
      members: []

::: litestar_mcp.mcp.transforms.Namespace
    options:
      members:
        - prefix
        - separator
        - resource_mode

::: litestar_mcp.mcp.transforms.ToolTransform
    options:
      members:
        - target
        - name
        - external_name

::: litestar_mcp.mcp.transforms.Visibility
    options:
      members:
        - allow
        - deny

::: litestar_mcp.mcp.transforms.VersionFilter
    options:
      members:
        - min_version
        - max_version
        - include_unversioned
        - deduplicate

## Sandboxed Code Mode

::: litestar_mcp.mcp.codemode.CodeModeConfig

::: litestar_mcp.mcp.codemode.CodeModeError

::: litestar_mcp.mcp.codemode.CodeMode
    options:
      members:
        - config

## Remote MCP Proxy

::: litestar_mcp.mcp.proxy.HeaderForwardingPolicy

::: litestar_mcp.mcp.proxy.ProxyConfig

::: litestar_mcp.mcp.proxy.create_proxy

## OpenAPI Importer

::: litestar_mcp.mcp.openapi_import.OpenAPIImportConfig

::: litestar_mcp.mcp.openapi_import.OpenAPIProvider
    options:
      members:
        - name
        - base_url
        - config
        - close

::: litestar_mcp.mcp.openapi_import.import_openapi

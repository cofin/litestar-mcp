---
title: Composition, Transforms, Proxy & OpenAPI API
---

# Composition and OpenAPI API

API reference for outbound URL policies, immutable primitive descriptors, layered providers, reversible transforms, sandboxed code mode, remote MCP proxies, and OpenAPI 3.x import.

For guides, see [Composition & Transforms](../learn/composition-and-transforms.md), [Proxies & OpenAPI Import](../learn/proxies-and-openapi.md), [Plugin & Configuration API](plugin-and-config.md), and [Multi-Transport Clients API](multi-transport-clients.md).

## Outbound URL Policy

::: litestar_mcp.mcp.OutboundURLPolicy

::: litestar_mcp.mcp.URLPolicyError

## Primitive Descriptors

::: litestar_mcp.mcp.providers.ToolDescriptor

::: litestar_mcp.mcp.providers.ResourceDescriptor

::: litestar_mcp.mcp.providers.ResourceTemplateDescriptor

::: litestar_mcp.mcp.providers.PromptDescriptor

## Providers

Concrete provider classes below implement the `Provider` protocol; only class-specific attributes and lifecycle methods are repeated on each subclass.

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

Concrete transforms inherit pass-through hooks from `BaseTransform` and implement the `Transform` protocol for tools, resources, and prompts.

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

## Code Mode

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

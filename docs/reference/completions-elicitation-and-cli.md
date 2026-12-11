---
title: Completions, Elicitation & CLI API
---

# Completions, Elicitation & CLI API

API reference for pluggable `completion/complete` callbacks (`CompletionRef`, `CompletionArgument`, `CompletionContext`, `CompletionResult`, `CompletionRegistration`, `CompletionRegistry`, `@mcp_completion`, `normalize_completion_result`), declarative MRTR form and URL elicitation (`Elicit`, `Resolve`, `ElicitationResponse`, `ElicitationDeclinedError`), and the developer-experience CLI planning and reporting models (`DevServerPlan`, `InspectReport`, `HostTargetSpec`, `InstallPlan`, `InstallResult`).

For usage examples and runtime patterns, see [Completions & Declarative Elicitation](../learn/completions-and-elicitation.md) and [CLI Reference](cli.md).

## Pluggable Completions

::: litestar_mcp.mcp.completions.MAX_COMPLETION_VALUES

::: litestar_mcp.mcp.completions.CompletionRef

::: litestar_mcp.mcp.completions.CompletionArgument

::: litestar_mcp.mcp.completions.CompletionContext

::: litestar_mcp.mcp.completions.CompletionResult

::: litestar_mcp.mcp.completions.CompletionRegistration

::: litestar_mcp.mcp.completions.CompletionRegistry

::: litestar_mcp.mcp.completions.mcp_completion

::: litestar_mcp.mcp.completions.normalize_completion_result

## Declarative Elicitation

::: litestar_mcp.mcp.elicitation.Elicit

::: litestar_mcp.mcp.elicitation.Resolve

::: litestar_mcp.mcp.elicitation.ElicitationResponse

::: litestar_mcp.mcp.elicitation.ElicitationDeclinedError

## CLI Developer Experience Models

::: litestar_mcp.cli.dev.DevServerPlan

::: litestar_mcp.cli.inspect.InspectReport

::: litestar_mcp.cli.install.HostTargetSpec

::: litestar_mcp.cli.install.InstallPlan

::: litestar_mcp.cli.install.InstallResult

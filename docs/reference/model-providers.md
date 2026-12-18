---
title: Model Providers & Resilience API
---

# Model Providers & Resilience API

API reference for built-in HTTP model adapters, failover wrappers, capability flags, and shared transport types.

For runtime configuration and agent specs, see [Agents, Sessions & Workflows API](agents-and-workflows.md).

## Providers

::: litestar_mcp.agent.providers.google.GoogleProvider

::: litestar_mcp.agent.providers.anthropic.AnthropicProvider

::: litestar_mcp.agent.providers.anthropic.AnthropicThinking

::: litestar_mcp.agent.providers.anthropic.AnthropicOutputConfig

::: litestar_mcp.agent.providers.responses.OpenAIProvider

::: litestar_mcp.agent.providers.responses.AzureOpenAIProvider

::: litestar_mcp.agent.providers.responses.OpenAIReasoning

::: litestar_mcp.agent.providers.chat.OpenAICompatibleProvider

::: litestar_mcp.agent.providers.chat.OpenRouterProvider

::: litestar_mcp.agent.providers.ollama.OllamaProvider

::: litestar_mcp.agent.providers.bedrock.BedrockProvider

::: litestar_mcp.agent.providers.bedrock.AwsCredentials

## Capabilities, Failover & Transport

::: litestar_mcp.agent.models.FallbackModelProvider

::: litestar_mcp.agent.models.ModelCapabilities

::: litestar_mcp.agent.models.GenerationOptions

::: litestar_mcp.agent.providers.ProviderTransport

::: litestar_mcp.agent.providers.ProviderHTTPError

::: litestar_mcp.agent.providers.ProviderStreamError

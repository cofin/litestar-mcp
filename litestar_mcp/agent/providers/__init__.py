"""Model provider adapters built on ``httpx2``."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.agent.providers._history import WireHistoryMemo as WireHistoryMemo
    from litestar_mcp.agent.providers._http import (
        ProviderDialect as ProviderDialect,
    )
    from litestar_mcp.agent.providers._http import (
        ProviderHTTPError as ProviderHTTPError,
    )
    from litestar_mcp.agent.providers._http import (
        ProviderStreamError as ProviderStreamError,
    )
    from litestar_mcp.agent.providers._http import (
        ProviderTransport as ProviderTransport,
    )
    from litestar_mcp.agent.providers.anthropic import (
        AnthropicOutputConfig as AnthropicOutputConfig,
    )
    from litestar_mcp.agent.providers.anthropic import (
        AnthropicProvider as AnthropicProvider,
    )
    from litestar_mcp.agent.providers.anthropic import (
        AnthropicThinking as AnthropicThinking,
    )
    from litestar_mcp.agent.providers.bedrock import (
        AwsCredentials as AwsCredentials,
    )
    from litestar_mcp.agent.providers.bedrock import (
        BedrockProvider as BedrockProvider,
    )
    from litestar_mcp.agent.providers.chat import (
        ChatProfile as ChatProfile,
    )
    from litestar_mcp.agent.providers.chat import (
        OpenAICompatibleProvider as OpenAICompatibleProvider,
    )
    from litestar_mcp.agent.providers.chat import (
        OpenRouterProvider as OpenRouterProvider,
    )
    from litestar_mcp.agent.providers.google import (
        GoogleProvider as GoogleProvider,
    )
    from litestar_mcp.agent.providers.ollama import OllamaProvider as OllamaProvider
    from litestar_mcp.agent.providers.responses import (
        AzureOpenAIProvider as AzureOpenAIProvider,
    )
    from litestar_mcp.agent.providers.responses import (
        OpenAIProvider as OpenAIProvider,
    )
    from litestar_mcp.agent.providers.responses import (
        OpenAIReasoning as OpenAIReasoning,
    )

__all__ = (
    "AnthropicOutputConfig",
    "AnthropicProvider",
    "AnthropicThinking",
    "AwsCredentials",
    "AzureOpenAIProvider",
    "BedrockProvider",
    "ChatProfile",
    "GoogleProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "OpenAIReasoning",
    "OpenRouterProvider",
    "ProviderDialect",
    "ProviderHTTPError",
    "ProviderStreamError",
    "ProviderTransport",
    "WireHistoryMemo",
)

_EXPORT_MODULES: "dict[str, str]" = {
    "AnthropicOutputConfig": "anthropic",
    "AnthropicProvider": "anthropic",
    "AnthropicThinking": "anthropic",
    "AwsCredentials": "bedrock",
    "AzureOpenAIProvider": "responses",
    "BedrockProvider": "bedrock",
    "ChatProfile": "chat",
    "GoogleProvider": "google",
    "OllamaProvider": "ollama",
    "OpenAICompatibleProvider": "chat",
    "OpenAIProvider": "responses",
    "OpenAIReasoning": "responses",
    "OpenRouterProvider": "chat",
    "ProviderDialect": "_http",
    "ProviderHTTPError": "_http",
    "ProviderStreamError": "_http",
    "ProviderTransport": "_http",
    "WireHistoryMemo": "_history",
}


def __getattr__(name: "str") -> "Any":
    """Lazily load the selected provider adapter or transport symbol on first access."""
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    module = importlib.import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> "list[str]":
    """Return available module attributes including lazy exports."""
    return sorted({*globals(), *__all__})

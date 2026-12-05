"""Agent abstractions and multi-model runtime."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.agent.bridges.a2a import agent_to_a2a as agent_to_a2a
    from litestar_mcp.agent.bridges.mcp import (
        agent_to_mcp as agent_to_mcp,
    )
    from litestar_mcp.agent.bridges.mcp import (
        discover_mcp_tools as discover_mcp_tools,
    )
    from litestar_mcp.agent.bridges.mcp import (
        mcp_to_tools as mcp_to_tools,
    )
    from litestar_mcp.agent.controller import (
        AgentChatController as AgentChatController,
    )
    from litestar_mcp.agent.controller import (
        ChatRequest as ChatRequest,
    )
    from litestar_mcp.agent.controller import (
        SessionHistory as SessionHistory,
    )
    from litestar_mcp.agent.controller import (
        SessionNotFoundError as SessionNotFoundError,
    )
    from litestar_mcp.agent.controller import (
        TurnResult as TurnResult,
    )
    from litestar_mcp.agent.guards import (
        BudgetExceededError as BudgetExceededError,
    )
    from litestar_mcp.agent.guards import (
        TurnBudget as TurnBudget,
    )
    from litestar_mcp.agent.models import (
        GoogleGenAIClient as GoogleGenAIClient,
    )
    from litestar_mcp.agent.models import (
        MockModelClient as MockModelClient,
    )
    from litestar_mcp.agent.models import (
        ModelClient as ModelClient,
    )
    from litestar_mcp.agent.models import (
        ModelDelta as ModelDelta,
    )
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
    from litestar_mcp.agent.providers.ollama import (
        OllamaProvider as OllamaProvider,
    )
    from litestar_mcp.agent.providers.responses import (
        AzureOpenAIProvider as AzureOpenAIProvider,
    )
    from litestar_mcp.agent.providers.responses import (
        OpenAIProvider as OpenAIProvider,
    )
    from litestar_mcp.agent.providers.responses import (
        OpenAIReasoning as OpenAIReasoning,
    )
    from litestar_mcp.agent.runtime import (
        AgentRuntime as AgentRuntime,
    )
    from litestar_mcp.agent.runtime import (
        TurnRequest as TurnRequest,
    )
    from litestar_mcp.agent.runtime import (
        TurnResponse as TurnResponse,
    )
    from litestar_mcp.agent.sessions import (
        ANONYMOUS_OWNER as ANONYMOUS_OWNER,
    )
    from litestar_mcp.agent.sessions import (
        LitestarStoreSessionStore as LitestarStoreSessionStore,
    )
    from litestar_mcp.agent.sessions import (
        MemorySessionStore as MemorySessionStore,
    )
    from litestar_mcp.agent.sessions import (
        SessionStore as SessionStore,
    )
    from litestar_mcp.agent.spec import (
        Agent as Agent,
    )
    from litestar_mcp.agent.spec import (
        AgentGroup as AgentGroup,
    )
    from litestar_mcp.agent.spec import (
        AgentMessage as AgentMessage,
    )
    from litestar_mcp.agent.spec import (
        ProviderReplay as ProviderReplay,
    )
    from litestar_mcp.agent.streaming import (
        AgentStreamFrame as AgentStreamFrame,
    )
    from litestar_mcp.agent.streaming import (
        iter_agent_stream as iter_agent_stream,
    )
    from litestar_mcp.agent.workflow import (
        DynamicWorkflow as DynamicWorkflow,
    )
    from litestar_mcp.agent.workflow import (
        StepResult as StepResult,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowContext as WorkflowContext,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowEngine as WorkflowEngine,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowNode as WorkflowNode,
    )

__all__ = (
    "ANONYMOUS_OWNER",
    "Agent",
    "AgentChatController",
    "AgentGroup",
    "AgentMessage",
    "AgentRuntime",
    "AgentStreamFrame",
    "AnthropicOutputConfig",
    "AnthropicProvider",
    "AnthropicThinking",
    "AwsCredentials",
    "AzureOpenAIProvider",
    "BedrockProvider",
    "BudgetExceededError",
    "ChatProfile",
    "ChatRequest",
    "DynamicWorkflow",
    "GoogleGenAIClient",
    "LitestarStoreSessionStore",
    "MemorySessionStore",
    "MockModelClient",
    "ModelClient",
    "ModelDelta",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "OpenAIReasoning",
    "OpenRouterProvider",
    "ProviderDialect",
    "ProviderHTTPError",
    "ProviderReplay",
    "ProviderStreamError",
    "ProviderTransport",
    "SessionHistory",
    "SessionNotFoundError",
    "SessionStore",
    "StepResult",
    "TurnBudget",
    "TurnRequest",
    "TurnResponse",
    "TurnResult",
    "WorkflowContext",
    "WorkflowEngine",
    "WorkflowNode",
    "agent_to_a2a",
    "agent_to_mcp",
    "discover_mcp_tools",
    "iter_agent_stream",
    "mcp_to_tools",
)


_MODULE_MAP: dict[str, str] = {
    "ANONYMOUS_OWNER": "litestar_mcp.agent.sessions",
    "Agent": "litestar_mcp.agent.spec",
    "AgentGroup": "litestar_mcp.agent.spec",
    "AgentMessage": "litestar_mcp.agent.spec",
    "ProviderReplay": "litestar_mcp.agent.spec",
    "AnthropicOutputConfig": "litestar_mcp.agent.providers.anthropic",
    "AnthropicProvider": "litestar_mcp.agent.providers.anthropic",
    "AnthropicThinking": "litestar_mcp.agent.providers.anthropic",
    "AwsCredentials": "litestar_mcp.agent.providers.bedrock",
    "AzureOpenAIProvider": "litestar_mcp.agent.providers.responses",
    "BedrockProvider": "litestar_mcp.agent.providers.bedrock",
    "ChatProfile": "litestar_mcp.agent.providers.chat",
    "OllamaProvider": "litestar_mcp.agent.providers.ollama",
    "OpenAICompatibleProvider": "litestar_mcp.agent.providers.chat",
    "OpenAIProvider": "litestar_mcp.agent.providers.responses",
    "OpenAIReasoning": "litestar_mcp.agent.providers.responses",
    "OpenRouterProvider": "litestar_mcp.agent.providers.chat",
    "ProviderDialect": "litestar_mcp.agent.providers._http",
    "ProviderHTTPError": "litestar_mcp.agent.providers._http",
    "ProviderStreamError": "litestar_mcp.agent.providers._http",
    "ProviderTransport": "litestar_mcp.agent.providers._http",
    "AgentRuntime": "litestar_mcp.agent.runtime",
    "TurnRequest": "litestar_mcp.agent.runtime",
    "TurnResponse": "litestar_mcp.agent.runtime",
    "AgentStreamFrame": "litestar_mcp.agent.streaming",
    "iter_agent_stream": "litestar_mcp.agent.streaming",
    "AgentChatController": "litestar_mcp.agent.controller",
    "ChatRequest": "litestar_mcp.agent.controller",
    "SessionHistory": "litestar_mcp.agent.controller",
    "SessionNotFoundError": "litestar_mcp.agent.controller",
    "TurnResult": "litestar_mcp.agent.controller",
    "BudgetExceededError": "litestar_mcp.agent.guards",
    "TurnBudget": "litestar_mcp.agent.guards",
    "GoogleGenAIClient": "litestar_mcp.agent.models",
    "LitestarStoreSessionStore": "litestar_mcp.agent.sessions",
    "MemorySessionStore": "litestar_mcp.agent.sessions",
    "MockModelClient": "litestar_mcp.agent.models",
    "ModelClient": "litestar_mcp.agent.models",
    "ModelDelta": "litestar_mcp.agent.models",
    "SessionStore": "litestar_mcp.agent.sessions",
    "DynamicWorkflow": "litestar_mcp.agent.workflow",
    "StepResult": "litestar_mcp.agent.workflow",
    "WorkflowContext": "litestar_mcp.agent.workflow",
    "WorkflowEngine": "litestar_mcp.agent.workflow",
    "WorkflowNode": "litestar_mcp.agent.workflow",
    "agent_to_a2a": "litestar_mcp.agent.bridges",
    "agent_to_mcp": "litestar_mcp.agent.bridges",
    "discover_mcp_tools": "litestar_mcp.agent.bridges",
    "mcp_to_tools": "litestar_mcp.agent.bridges",
}


def __getattr__(name: str) -> Any:
    """Lazily import agent attributes on demand."""
    if mod_path := _MODULE_MAP.get(name):
        mod = importlib.import_module(mod_path)
        return getattr(mod, name)

    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """Return available module attributes including lazy exports."""
    return sorted({*globals(), *__all__})

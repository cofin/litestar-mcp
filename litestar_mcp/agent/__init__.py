"""Agent abstractions and multi-model runtime."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.agent.bridges.a2a import a2a_to_tools as a2a_to_tools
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
    from litestar_mcp.agent.bridges.mcp import (
        workflow_to_mcp as workflow_to_mcp,
    )
    from litestar_mcp.agent.classifiers import (
        Binary as Binary,
    )
    from litestar_mcp.agent.classifiers import (
        BinaryAnswer as BinaryAnswer,
    )
    from litestar_mcp.agent.classifiers import (
        Choice as Choice,
    )
    from litestar_mcp.agent.classifiers import (
        ChoiceAnswer as ChoiceAnswer,
    )
    from litestar_mcp.agent.classifiers import (
        Classifier as Classifier,
    )
    from litestar_mcp.agent.classifiers import (
        ClassifierResponse as ClassifierResponse,
    )
    from litestar_mcp.agent.classifiers import (
        GeminiDecisionsClassifier as GeminiDecisionsClassifier,
    )
    from litestar_mcp.agent.classifiers import (
        LlmClassifier as LlmClassifier,
    )
    from litestar_mcp.agent.classifiers import (
        OpenAIDecisionsClassifier as OpenAIDecisionsClassifier,
    )
    from litestar_mcp.agent.classifiers import (
        RefusalAnswer as RefusalAnswer,
    )
    from litestar_mcp.agent.classifiers import (
        Score as Score,
    )
    from litestar_mcp.agent.classifiers import (
        ScoreAnswer as ScoreAnswer,
    )
    from litestar_mcp.agent.classifiers import (
        TypesafeDecisionsClassifier as TypesafeDecisionsClassifier,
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
    from litestar_mcp.agent.environment import (
        AgentEnvironment as AgentEnvironment,
    )
    from litestar_mcp.agent.environment import (
        EnvironmentAccessError as EnvironmentAccessError,
    )
    from litestar_mcp.agent.environment import (
        EnvironmentScope as EnvironmentScope,
    )
    from litestar_mcp.agent.environment import (
        LocalEnvironment as LocalEnvironment,
    )
    from litestar_mcp.agent.guards import (
        BudgetExceededError as BudgetExceededError,
    )
    from litestar_mcp.agent.guards import (
        TurnBudget as TurnBudget,
    )
    from litestar_mcp.agent.hooks import (
        ClassifierToolGate as ClassifierToolGate,
    )
    from litestar_mcp.agent.hooks import (
        CompactionHook as CompactionHook,
    )
    from litestar_mcp.agent.hooks import (
        ContextFilterHook as ContextFilterHook,
    )
    from litestar_mcp.agent.hooks import (
        ModelConsultTool as ModelConsultTool,
    )
    from litestar_mcp.agent.hooks import (
        OutputScreeningHook as OutputScreeningHook,
    )
    from litestar_mcp.agent.hooks import (
        ReflectAndRetryHook as ReflectAndRetryHook,
    )
    from litestar_mcp.agent.hooks import (
        ToolCallIntegrityHook as ToolCallIntegrityHook,
    )
    from litestar_mcp.agent.models import (
        FallbackModelProvider as FallbackModelProvider,
    )
    from litestar_mcp.agent.models import (
        GenerationOptions as GenerationOptions,
    )
    from litestar_mcp.agent.models import (
        GoogleGenAIClient as GoogleGenAIClient,
    )
    from litestar_mcp.agent.models import (
        MockModelClient as MockModelClient,
    )
    from litestar_mcp.agent.models import (
        ModelCapabilities as ModelCapabilities,
    )
    from litestar_mcp.agent.models import (
        ModelClient as ModelClient,
    )
    from litestar_mcp.agent.models import (
        ModelDelta as ModelDelta,
    )
    from litestar_mcp.agent.models import (
        ServiceTier as ServiceTier,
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
    from litestar_mcp.agent.providers.google import (
        GoogleProvider as GoogleProvider,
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
        HookContext as HookContext,
    )
    from litestar_mcp.agent.runtime import (
        HookSuppress as HookSuppress,
    )
    from litestar_mcp.agent.runtime import (
        ModelHookRequest as ModelHookRequest,
    )
    from litestar_mcp.agent.runtime import (
        RuntimeHook as RuntimeHook,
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
        BufferedSessionStore as BufferedSessionStore,
    )
    from litestar_mcp.agent.sessions import (
        LitestarStoreSessionStore as LitestarStoreSessionStore,
    )
    from litestar_mcp.agent.sessions import (
        MemorySessionStore as MemorySessionStore,
    )
    from litestar_mcp.agent.sessions import (
        SessionRevisionConflictError as SessionRevisionConflictError,
    )
    from litestar_mcp.agent.sessions import (
        SessionSnapshot as SessionSnapshot,
    )
    from litestar_mcp.agent.sessions import (
        SessionStateError as SessionStateError,
    )
    from litestar_mcp.agent.sessions import (
        SessionStore as SessionStore,
    )
    from litestar_mcp.agent.spec import (
        FINISH_TASK_TOOL_NAME as FINISH_TASK_TOOL_NAME,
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
        AgentMode as AgentMode,
    )
    from litestar_mcp.agent.spec import (
        ContentPart as ContentPart,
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
        DEFAULT_ROUTE as DEFAULT_ROUTE,
    )
    from litestar_mcp.agent.workflow import (
        ClassifierNode as ClassifierNode,
    )
    from litestar_mcp.agent.workflow import (
        DynamicWorkflow as DynamicWorkflow,
    )
    from litestar_mcp.agent.workflow import (
        Edge as Edge,
    )
    from litestar_mcp.agent.workflow import (
        JoinNode as JoinNode,
    )
    from litestar_mcp.agent.workflow import (
        RequestInput as RequestInput,
    )
    from litestar_mcp.agent.workflow import (
        RetryConfig as RetryConfig,
    )
    from litestar_mcp.agent.workflow import (
        RouteDecision as RouteDecision,
    )
    from litestar_mcp.agent.workflow import (
        StepResult as StepResult,
    )
    from litestar_mcp.agent.workflow import (
        ToolNode as ToolNode,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowContext as WorkflowContext,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowEngine as WorkflowEngine,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowEvent as WorkflowEvent,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowNode as WorkflowNode,
    )
    from litestar_mcp.agent.workflow import (
        WorkflowStatus as WorkflowStatus,
    )

__all__ = (
    "ANONYMOUS_OWNER",
    "DEFAULT_ROUTE",
    "FINISH_TASK_TOOL_NAME",
    "Agent",
    "AgentChatController",
    "AgentEnvironment",
    "AgentGroup",
    "AgentMessage",
    "AgentMode",
    "AgentRuntime",
    "AgentStreamFrame",
    "AnthropicOutputConfig",
    "AnthropicProvider",
    "AnthropicThinking",
    "AwsCredentials",
    "AzureOpenAIProvider",
    "BedrockProvider",
    "Binary",
    "BinaryAnswer",
    "BudgetExceededError",
    "BufferedSessionStore",
    "ChatProfile",
    "ChatRequest",
    "Choice",
    "ChoiceAnswer",
    "Classifier",
    "ClassifierNode",
    "ClassifierResponse",
    "ClassifierToolGate",
    "CompactionHook",
    "ContentPart",
    "ContextFilterHook",
    "DynamicWorkflow",
    "Edge",
    "EnvironmentAccessError",
    "EnvironmentScope",
    "FallbackModelProvider",
    "GeminiDecisionsClassifier",
    "GenerationOptions",
    "GoogleGenAIClient",
    "GoogleProvider",
    "HookContext",
    "HookSuppress",
    "JoinNode",
    "LitestarStoreSessionStore",
    "LlmClassifier",
    "LocalEnvironment",
    "MemorySessionStore",
    "MockModelClient",
    "ModelCapabilities",
    "ModelClient",
    "ModelConsultTool",
    "ModelDelta",
    "ModelHookRequest",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIDecisionsClassifier",
    "OpenAIProvider",
    "OpenAIReasoning",
    "OpenRouterProvider",
    "OutputScreeningHook",
    "ProviderDialect",
    "ProviderHTTPError",
    "ProviderReplay",
    "ProviderStreamError",
    "ProviderTransport",
    "ReflectAndRetryHook",
    "RefusalAnswer",
    "RequestInput",
    "RetryConfig",
    "RouteDecision",
    "RuntimeHook",
    "Score",
    "ScoreAnswer",
    "ServiceTier",
    "SessionHistory",
    "SessionNotFoundError",
    "SessionRevisionConflictError",
    "SessionSnapshot",
    "SessionStateError",
    "SessionStore",
    "StepResult",
    "ToolCallIntegrityHook",
    "ToolNode",
    "TurnBudget",
    "TurnRequest",
    "TurnResponse",
    "TurnResult",
    "TypesafeDecisionsClassifier",
    "WorkflowContext",
    "WorkflowEngine",
    "WorkflowEvent",
    "WorkflowNode",
    "WorkflowStatus",
    "a2a_to_tools",
    "agent_to_a2a",
    "agent_to_mcp",
    "discover_mcp_tools",
    "iter_agent_stream",
    "mcp_to_tools",
    "workflow_to_mcp",
)


_MODULE_MAP: dict[str, str] = {
    "ANONYMOUS_OWNER": "litestar_mcp.agent.sessions",
    "Agent": "litestar_mcp.agent.spec",
    "AgentGroup": "litestar_mcp.agent.spec",
    "AgentMessage": "litestar_mcp.agent.spec",
    "AgentMode": "litestar_mcp.agent.spec",
    "ContentPart": "litestar_mcp.agent.spec",
    "FINISH_TASK_TOOL_NAME": "litestar_mcp.agent.spec",
    "ProviderReplay": "litestar_mcp.agent.spec",
    "AnthropicOutputConfig": "litestar_mcp.agent.providers.anthropic",
    "AnthropicProvider": "litestar_mcp.agent.providers.anthropic",
    "AnthropicThinking": "litestar_mcp.agent.providers.anthropic",
    "AwsCredentials": "litestar_mcp.agent.providers.bedrock",
    "AzureOpenAIProvider": "litestar_mcp.agent.providers.responses",
    "BedrockProvider": "litestar_mcp.agent.providers.bedrock",
    "ChatProfile": "litestar_mcp.agent.providers.chat",
    "GoogleProvider": "litestar_mcp.agent.providers.google",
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
    "HookContext": "litestar_mcp.agent.runtime",
    "HookSuppress": "litestar_mcp.agent.runtime",
    "ModelHookRequest": "litestar_mcp.agent.runtime",
    "RuntimeHook": "litestar_mcp.agent.runtime",
    "TurnRequest": "litestar_mcp.agent.runtime",
    "TurnResponse": "litestar_mcp.agent.runtime",
    "ClassifierToolGate": "litestar_mcp.agent.hooks",
    "CompactionHook": "litestar_mcp.agent.hooks",
    "ContextFilterHook": "litestar_mcp.agent.hooks",
    "ModelConsultTool": "litestar_mcp.agent.hooks",
    "OutputScreeningHook": "litestar_mcp.agent.hooks",
    "ReflectAndRetryHook": "litestar_mcp.agent.hooks",
    "ToolCallIntegrityHook": "litestar_mcp.agent.hooks",
    "AgentStreamFrame": "litestar_mcp.agent.streaming",
    "iter_agent_stream": "litestar_mcp.agent.streaming",
    "AgentChatController": "litestar_mcp.agent.controller",
    "ChatRequest": "litestar_mcp.agent.controller",
    "SessionHistory": "litestar_mcp.agent.controller",
    "SessionNotFoundError": "litestar_mcp.agent.controller",
    "TurnResult": "litestar_mcp.agent.controller",
    "BudgetExceededError": "litestar_mcp.agent.guards",
    "TurnBudget": "litestar_mcp.agent.guards",
    "FallbackModelProvider": "litestar_mcp.agent.models",
    "GenerationOptions": "litestar_mcp.agent.models",
    "GoogleGenAIClient": "litestar_mcp.agent.models",
    "BufferedSessionStore": "litestar_mcp.agent.sessions",
    "LitestarStoreSessionStore": "litestar_mcp.agent.sessions",
    "MemorySessionStore": "litestar_mcp.agent.sessions",
    "MockModelClient": "litestar_mcp.agent.models",
    "ModelCapabilities": "litestar_mcp.agent.models",
    "ModelClient": "litestar_mcp.agent.models",
    "ModelDelta": "litestar_mcp.agent.models",
    "ServiceTier": "litestar_mcp.agent.models",
    "SessionRevisionConflictError": "litestar_mcp.agent.sessions",
    "SessionSnapshot": "litestar_mcp.agent.sessions",
    "SessionStateError": "litestar_mcp.agent.sessions",
    "SessionStore": "litestar_mcp.agent.sessions",
    "Binary": "litestar_mcp.agent.classifiers",
    "BinaryAnswer": "litestar_mcp.agent.classifiers",
    "Choice": "litestar_mcp.agent.classifiers",
    "ChoiceAnswer": "litestar_mcp.agent.classifiers",
    "Classifier": "litestar_mcp.agent.classifiers",
    "ClassifierResponse": "litestar_mcp.agent.classifiers",
    "GeminiDecisionsClassifier": "litestar_mcp.agent.classifiers",
    "LlmClassifier": "litestar_mcp.agent.classifiers",
    "OpenAIDecisionsClassifier": "litestar_mcp.agent.classifiers",
    "RefusalAnswer": "litestar_mcp.agent.classifiers",
    "Score": "litestar_mcp.agent.classifiers",
    "ScoreAnswer": "litestar_mcp.agent.classifiers",
    "TypesafeDecisionsClassifier": "litestar_mcp.agent.classifiers",
    "DEFAULT_ROUTE": "litestar_mcp.agent.workflow",
    "ClassifierNode": "litestar_mcp.agent.workflow",
    "DynamicWorkflow": "litestar_mcp.agent.workflow",
    "Edge": "litestar_mcp.agent.workflow",
    "JoinNode": "litestar_mcp.agent.workflow",
    "RequestInput": "litestar_mcp.agent.workflow",
    "RetryConfig": "litestar_mcp.agent.workflow",
    "RouteDecision": "litestar_mcp.agent.workflow",
    "StepResult": "litestar_mcp.agent.workflow",
    "ToolNode": "litestar_mcp.agent.workflow",
    "WorkflowContext": "litestar_mcp.agent.workflow",
    "WorkflowEngine": "litestar_mcp.agent.workflow",
    "WorkflowEvent": "litestar_mcp.agent.workflow",
    "WorkflowNode": "litestar_mcp.agent.workflow",
    "WorkflowStatus": "litestar_mcp.agent.workflow",
    "AgentEnvironment": "litestar_mcp.agent.environment",
    "EnvironmentAccessError": "litestar_mcp.agent.environment",
    "EnvironmentScope": "litestar_mcp.agent.environment",
    "LocalEnvironment": "litestar_mcp.agent.environment",
    "a2a_to_tools": "litestar_mcp.agent.bridges",
    "agent_to_a2a": "litestar_mcp.agent.bridges",
    "agent_to_mcp": "litestar_mcp.agent.bridges",
    "discover_mcp_tools": "litestar_mcp.agent.bridges",
    "mcp_to_tools": "litestar_mcp.agent.bridges",
    "workflow_to_mcp": "litestar_mcp.agent.bridges",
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

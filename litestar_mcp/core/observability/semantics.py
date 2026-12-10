"""OpenTelemetry semantic convention constants for AI agent and tool operations."""

GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_AGENT_NAME = "gen_ai.agent.name"
GEN_AI_CONVERSATION_ID = "gen_ai.conversation.id"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"

GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_TOOL_CALL_ID = "gen_ai.tool.call.id"
ERROR_TYPE = "error.type"

LITESTAR_MCP_AGENT_GROUP = "litestar_mcp.agent.group"
LITESTAR_MCP_TURN_ID = "litestar_mcp.turn.id"

MCP_METHOD_NAME = "mcp.method.name"
MCP_PROTOCOL_VERSION = "mcp.protocol.version"
MCP_SESSION_ID = "mcp.session.id"
MCP_RESOURCE_URI = "mcp.resource.uri"
MCP_PROMPT_NAME = "mcp.prompt.name"

JSONRPC_PROTOCOL_VERSION = "jsonrpc.protocol.version"
JSONRPC_REQUEST_ID = "jsonrpc.request.id"
JSONRPC_ERROR_CODE = "jsonrpc.error.code"

__all__ = (
    "ERROR_TYPE",
    "GEN_AI_AGENT_NAME",
    "GEN_AI_CONVERSATION_ID",
    "GEN_AI_OPERATION_NAME",
    "GEN_AI_PROVIDER_NAME",
    "GEN_AI_REQUEST_MODEL",
    "GEN_AI_TOOL_CALL_ID",
    "GEN_AI_TOOL_NAME",
    "GEN_AI_USAGE_INPUT_TOKENS",
    "GEN_AI_USAGE_OUTPUT_TOKENS",
    "JSONRPC_ERROR_CODE",
    "JSONRPC_PROTOCOL_VERSION",
    "JSONRPC_REQUEST_ID",
    "LITESTAR_MCP_AGENT_GROUP",
    "LITESTAR_MCP_TURN_ID",
    "MCP_METHOD_NAME",
    "MCP_PROMPT_NAME",
    "MCP_PROTOCOL_VERSION",
    "MCP_RESOURCE_URI",
    "MCP_SESSION_ID",
)

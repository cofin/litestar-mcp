---
title: API Reference
---

# API Reference

This reference documents the public Python API, CLI subcommands, and contributor workflow for `litestar-mcp`. Every class, protocol, struct, decorator, and function listed in these chapters is rendered directly from static AST and PEP 257 attribute docstrings.

## Package Boundaries & Import Surface

`litestar-mcp` is organized into focused subpackages so optional integrations (`litestar-queues`, `a2a-sdk`, `google-genai`, `opentelemetry-api`, `dishka`, `litestar-security`, `pyjwt`) are never imported unless configured by your application.

| Package Namespace | Optional Extra | Responsibilities & Primary Exports |
| :--- | :--- | :--- |
| `litestar_mcp` | Base package | Top-level convenience re-exports (`LitestarMCP`, `MCP`, `SUPPORTED_PROTOCOL_VERSIONS`, `MCPConfig`, `MCPOptKeys`, `MCPTaskConfig`, `MCPSkillsConfig`, `MCPRequestStateConfig`, `MCPRequestStateStore`, `RedisRequestStateStore`, `RequestStateRecord`, `MCPController`, `PromptController`, `SkillController`, `@mcp_tool`, `@mcp_resource`, `@mcp_prompt`, `@mcp_completion`, `@tool`, `@prompt`, `Skill`, `SkillFile`, `SkillSource`, `FilesystemSkillSource`, `SkillCatalog`, `SkillIntegrityError`, `PromptMessage`, `MCPToolResult`, `MCPResourceLink`, `MCPBlobResource`, `MCPInputRequiredResult`, `Elicit`, `Resolve`, `ElicitationResponse`, `ElicitationDeclinedError`, `CompletionRef`, `CompletionArgument`, `CompletionContext`, `CompletionResult`, `CompletionRegistration`, `CompletionRegistry`, `MCPRequestContext`, `confirm_tool_call`, `get_mcp_request_context`, `MCPStdioContext`) and lazy resolution for `LitestarA2A`, `A2AConfig`, `litestar_mcp.agent`, composition and OpenAPI primitives (`Provider`, `LocalProvider`, `MountedServerProvider`, `ProxyProvider`, `Transform`, `Namespace`, `ToolTransform`, `Visibility`, `VersionFilter`, `CodeMode`, `CodeModeConfig`, `OutboundURLPolicy`, `HeaderForwardingPolicy`, `create_proxy`, `OpenAPIImportConfig`, `OpenAPIProvider`), and multi-transport clients (`MCPClientTransport`, `StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`, `ClientGroup`, `OAuthClientConfig`, `OAuthClientProvider`, `MCPClientConfigPolicy`, `load_mcp_servers_config`, `load_client_group`). |
| `litestar_mcp.core` | Base package (`opentelemetry` optional) | Protocol-agnostic primitives: `Tool`, `ToolCall`, `ToolResult`, `ToolArgumentError`, `@tool`, `ToolContext`, JSON-RPC 2.0 models (`JSONRPCRequest`, `JSONRPCError`, `JSONRPCErrorException`), SSE `SubscriptionManager` and RFC 5424 logging helpers (`MCPLogLevel`, `MCP_LOG_LEVELS`, `validate_log_level`, `log_level_allows`), structured output schema synthesis (`type_to_output_schema`, `unwrap_root_object_schema`, `generate_output_schema_for_handler`, `typed_dict_to_json_schema`), OpenTelemetry `TelemetryConfig` and `SpanManager`, JSON serialization helpers (`encode_json`, `decode_json`, `to_json`, `from_json`), and core exceptions (`LitestarMCPError`, `MissingDependencyError`, `BridgeConnectionError`, `BridgeMessageTooLargeError`). |
| `litestar_mcp.mcp` | Base package (`litestar-mcp[oauth]` optional) | MCP server runtime, route discovery, `Registry`, `MCPHandlerService`, `MCPSession` and `MCPSessionStore`, `SEP-1865` UI constants (`UI_EXTENSION`, `UI_MIME_TYPE`), internal ASGI execution (`execute_tool`, `execute_handler_response`, `blank_http_scope`), `MCPTaskStore` and `MCPTaskRuntime`, pluggable completions (`CompletionRegistry`, `@mcp_completion`, `normalize_completion_result`), declarative MRTR elicitation (`Elicit`, `Resolve`, `ElicitationResponse`, `ElicitationDeclinedError`), Agent Skills (`SkillCatalog`, `SkillIntegrityError`), JSON-RPC dispatch middleware (`MCPMiddleware`, `ErrorHandlingMiddleware`, `TimingMiddleware`, `LoggingMiddleware`, `TelemetryMiddleware`, `ResponseCachingMiddleware`, `RateLimitingMiddleware`, `RetryMiddleware`), remote MCP readiness validation (`validate_mcp_readiness`, `validate_oauth_readiness`, `validate_tool_catalog`, `ReadinessReport`, `ValidationIssue`), layered providers and reversible transforms (`Provider`, `ScopedProvider`, `LocalProvider`, `MountedServerProvider`, `ProxyProvider`, `PipelineCatalog`, `Transform`, `BaseTransform`, `Namespace`, `ToolTransform`, `Visibility`, `VersionFilter`, `CodeMode`, `CodeModeConfig`), fail-closed remote proxy and SSRF URL policy (`OutboundURLPolicy`, `URLPolicyError`, `HeaderForwardingPolicy`, `ProxyConfig`, `create_proxy`), OpenAPI 3.x import (`OpenAPIImportConfig`, `OpenAPIProvider`, `import_openapi`), multi-transport outbound clients and client OAuth (`litestar_mcp.mcp.transports`: `MCPClientTransport`, `BaseMCPClientTransport`, `StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`, `ClientGroup`, `OAuthClientProvider`, `load_mcp_servers_config`, `load_client_group`), `stdio` transport (`ASGIStreamingTransport`, `run_stdio`, `run_stdio_async`), Streamable HTTP bridge (`run_bridge`, `run_stdio_streamable_http_bridge`), `MCPStreamableHTTPClient`, and CLI group (`litestar mcp stdio`, `bridge`, `export-tool-spec`, `export-aistudio`, `validate`, `list-tools`, `list-resources`, `list-skills`, `run`, `dev`, `inspect`, `install`). |
| `litestar_mcp.cli` | Base package | Developer-experience CLI commands and planning models: live dev server launcher (`dev_command`, `DevServerPlan`, `build_dev_plan`, `resolve_asgi_server`, `run_dev_server`), offline capability introspection (`inspect_command`, `InspectReport`, `InspectToolSummary`, `InspectResourceSummary`, `InspectPromptSummary`, `InspectSkillSummary`, `InspectCompletionSummary`, `build_inspect_report`), and atomic JSON/TOML MCP host installer (`install_command`, `HOST_TARGETS`, `HostTargetSpec`, `InstallPlan`, `InstallResult`, `plan_host_install`, `apply_host_install`, `resolve_host_config_path`). |
| `litestar_mcp.mcp.auth` | `litestar-mcp[oauth]` | OAuth 2.1 resource server metadata and authentication (`OAuthAuthConfig`, `OAuthMetadataConfig`, `ProtectedResourceMetadata`, `MCPOAuthMiddleware`, `VerifiedToken`, `TokenVerificationError`), token verifiers (`TokenVerifier`, `StaticTokenVerifier`, `IntrospectionTokenVerifier`, `JWTVerifier` requiring `pyjwt[crypto]`), upstream provider presets (`UpstreamOAuthProviderConfig`, `google_oauth_provider`, `github_oauth_provider`, `oidc_provider`, `discover_oidc_provider`), and built-in DCR/CIMD PKCE proxy (`OAuthProxyConfig`, `OAuthProxyService`, `build_oauth_proxy_router`). |
| `litestar_mcp.queues` | `litestar-mcp[queues]` | Distributed execution on `litestar-queues`: `QueueTaskExecutor`, `run_mcp_tool_task`, `DurableWorkflowEngine`, `WorkflowStore`, `WorkflowRun`, `NodeRecord`, `TaskDependencyChain`, `QueuedAgentChatController`, `QueuedTurnManager`, `QueuedTurn`, `AgentRegistry`, `PrincipalSnapshot`, and `run_agent_turn`. |
| `litestar_mcp.agent` | Base package (`google-genai` / `a2a` / `botocore` optional) | Multi-agent orchestration, model providers, and in-process workflows: `Agent`, `AgentGroup`, `AgentMessage`, `ProviderReplay`, `AgentRuntime`, `TurnRequest`, `TurnResponse`, `TurnBudget`, `BudgetExceededError`, `AgentChatController`, `SessionStore` (`ANONYMOUS_OWNER`, `MemorySessionStore`, `LitestarStoreSessionStore`), `ModelClient` (`GoogleGenAIClient`, `MockModelClient`, `AnthropicProvider`, `OpenAIProvider`, `AzureOpenAIProvider`, `OpenAICompatibleProvider`, `OpenRouterProvider`, `OllamaProvider`, `BedrockProvider`, `AwsCredentials`), `AgentStreamFrame`, `DynamicWorkflow`, `WorkflowNode`, `WorkflowEngine`, and `litestar_mcp.agent.bridges`. |
| `litestar_mcp.a2a` | `litestar-mcp[a2a]` | Agent-to-Agent (A2A 1.0) protocol plugin (`LitestarA2A`, `A2AConfig`) mounting JSON-RPC 2.0 (`POST /a2a`), optional `HTTP+JSON` REST routes, and `/.well-known/agent-card.json` discovery around `a2a-sdk`. |
| `litestar_mcp.utils` | Base package | Route and function decorators (`mcp_tool`, `mcp_resource`, `mcp_prompt`), schema description bounds validation (`validate_tool_descriptions`), and handler signature introspection helpers. |

## Reference Chapters

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3><a href="plugin-and-config.md">Plugin &amp; Configuration</a></h3>
      <p><code>LitestarMCP</code> plugin lifecycle, <code>MCPConfig</code> (<code>auto_output_schema</code>, <code>filter_app_only_tools</code>, <code>ui_mime_types</code>, <code>enable_get_sse</code>, <code>session_ttl_seconds</code>, <code>logging</code>, <code>default_log_level</code>, <code>subscription_authorizer</code>, <code>allowed_hosts</code>, <code>max_subscriptions_per_session</code>, <code>tool_request_state</code>), <code>MCPOptKeys</code> descriptor and schema keys, <code>MCPTaskConfig</code>, <code>MCPSkillsConfig</code> (<code>expose_as_prompts</code>, <code>list_changed</code>), <code>MCPSession</code>, <code>MCPSessionStore</code>, and protocol/session constants.</p>
    </div>
    <a href="plugin-and-config.md">Plugin &amp; Config API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="request-state-and-sessions.md">Standalone MCP, Request State &amp; Runtime</a></h3>
      <p>Standalone <code>MCP</code> application wrapper, <code>MCPRequestStateConfig</code>, <code>MCPRequestStateStore</code>, <code>RequestStateRecord</code>, <code>RedisRequestStateStore</code>, <code>confirm_tool_call</code>, tool-call hooks (<code>BeforeToolCallHook</code>, <code>AfterToolCallHook</code>), Streamable HTTP <code>MCPController</code>, and <code>MCPHandlerService</code>.</p>
    </div>
    <a href="request-state-and-sessions.md">Standalone &amp; Runtime API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="primitives-and-skills.md">Primitives &amp; Registry</a></h3>
      <p><code>@mcp_tool</code> (<code>output_schema</code>), <code>@mcp_resource</code>, <code>@mcp_prompt</code>, SEP-1865 <code>title</code> / <code>icons</code> / <code>_meta</code> (<code>meta</code>), <code>classify_resource_uri</code>, top-level <code>SkillCatalog</code>, <code>filter_skills</code>, <code>Registry</code>, and <code>MCPRequestContext.log()</code> / <code>ui_capabilities</code> / <code>session_id</code>.</p>
    </div>
    <a href="primitives-and-skills.md">Primitives &amp; Registry API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="skills.md">Controllers, Skills &amp; Content</a></h3>
      <p>Class-based <code>PromptController</code> and <code>SkillController</code> routers, <code>@prompt</code>, <code>PromptMessage</code>, Agent Skills (<code>SkillSource</code>, <code>FilesystemSkillSource</code>, <code>Skill</code>, <code>SkillFile</code>, <code>SkillIntegrityError</code>), structured content return types (<code>MCPToolResult</code>, <code>MCPResourceLink</code>, <code>MCPBlobResource</code>, <code>MCPInputRequiredResult</code>), <code>ResourceTemplate</code>, <code>PromptRegistration</code>, and <code>get_mcp_request_context(default=...)</code>.</p>
    </div>
    <a href="skills.md">Controllers, Skills &amp; Content API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="tasks-and-queues.md">Tasks, Queues &amp; Durable Workflows</a></h3>
      <p><code>MCPTaskExecutor</code>, <code>MCPTaskRuntime</code>, <code>MCPTaskStore</code>, <code>TaskRecord</code>, <code>ToolTaskCall</code> (<code>progress_token</code>, <code>session_id</code>, <code>log_level</code>), <code>QueueTaskExecutor</code>, <code>DurableWorkflowEngine</code>, <code>WorkflowStore</code>, <code>TaskDependencyChain</code>, <code>QueuedAgentChatController</code>, and <code>QueuedTurnManager</code>.</p>
    </div>
    <a href="tasks-and-queues.md">Tasks &amp; Queues API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="agents-and-workflows.md">Agents, Sessions &amp; Workflows</a></h3>
      <p><code>Agent</code>, <code>AgentGroup</code>, <code>AgentRuntime</code>, <code>TurnBudget</code>, <code>AgentChatController</code>, <code>SessionStore</code> backends, <code>GoogleGenAIClient</code>, streaming provider adapters (<code>AnthropicProvider</code>, <code>OpenAIProvider</code>, <code>AzureOpenAIProvider</code>, <code>OpenAICompatibleProvider</code>, <code>OpenRouterProvider</code>, <code>OllamaProvider</code>, <code>BedrockProvider</code>), <code>AgentStreamFrame</code>, <code>DynamicWorkflow</code>, and <code>WorkflowEngine</code>.</p>
    </div>
    <a href="agents-and-workflows.md">Agents &amp; Workflows API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="a2a-and-bridges.md">A2A 1.0, Bridges &amp; Transports</a></h3>
      <p><code>LitestarA2A</code>, <code>A2AConfig</code>, bidirectional MCP and A2A bridges (<code>agent_to_mcp</code>, <code>mcp_to_tools(..., include_app_only=...)</code>, <code>discover_mcp_tools</code>, <code>agent_to_a2a</code>), <code>MCPStdioContext</code>, HTTP bridge runners, and <code>MCPStreamableHTTPClient</code> (<code>2025-11-25</code> sessions, logging, subscriptions, <code>list_skills</code>, <code>get_skill</code>, <code>read_skill_directory</code>).</p>
    </div>
    <a href="a2a-and-bridges.md">A2A &amp; Bridges API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="core-and-observability.md">Core Primitives &amp; Observability</a></h3>
      <p>Core <code>Tool</code> and <code>@tool</code>, <code>ToolContext</code>, <code>TelemetryConfig</code>, <code>SpanManager</code>, RFC 5424 logging helpers (<code>MCPLogLevel</code>, <code>validate_log_level</code>, <code>log_level_allows</code>), scoped <code>SubscriptionManager</code> streams, output schema synthesis, JSON-RPC 2.0 structures, exception hierarchy, and internal ASGI executors.</p>
    </div>
    <a href="core-and-observability.md">Core &amp; Observability API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="oauth-and-middleware.md">OAuth 2.1, Middleware &amp; Readiness</a></h3>
      <p>OAuth 2.1 resource server configuration and RFC 9728 discovery (<code>OAuthAuthConfig</code>, <code>OAuthMetadataConfig</code>, <code>MCPOAuthMiddleware</code>), token verifiers (<code>JWTVerifier</code>, <code>IntrospectionTokenVerifier</code>, <code>StaticTokenVerifier</code>), DCR/CIMD proxy (<code>OAuthProxyConfig</code>, <code>OAuthProxyService</code>), composable <code>JSONRPCMiddleware</code> and <code>MCPMiddleware</code> classes, and readiness checks (<code>validate_mcp_readiness</code>, <code>validate_oauth_readiness</code>, <code>validate_tool_catalog</code>).</p>
    </div>
    <a href="oauth-and-middleware.md">OAuth, Middleware &amp; Readiness API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="composition-and-openapi.md">Composition, Transforms, Proxy &amp; OpenAPI</a></h3>
      <p>Layered providers (<code>Provider</code>, <code>ScopedProvider</code>, <code>LocalProvider</code>, <code>MountedServerProvider</code>, <code>ProxyProvider</code>), primitive descriptors, reversible transforms (<code>PipelineCatalog</code>, <code>Transform</code>, <code>BaseTransform</code>, <code>Namespace</code>, <code>ToolTransform</code>, <code>Visibility</code>, <code>VersionFilter</code>), sandboxed <code>CodeMode</code>, remote proxy (<code>OutboundURLPolicy</code>, <code>HeaderForwardingPolicy</code>, <code>ProxyConfig</code>, <code>create_proxy</code>), and OpenAPI 3.x import (<code>OpenAPIImportConfig</code>, <code>OpenAPIProvider</code>, <code>import_openapi</code>).</p>
    </div>
    <a href="composition-and-openapi.md">Composition &amp; OpenAPI API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="multi-transport-clients.md">Multi-Transport MCP Clients &amp; Client OAuth</a></h3>
      <p>Unified outbound client protocol (<code>MCPClientTransport</code>, <code>BaseMCPClientTransport</code>), transports (<code>StreamableHTTPTransport</code>, <code>StdioClientTransport</code>, <code>StdioServerCommandPolicy</code>, <code>LegacySSEClientTransport</code>), fail-closed <code>mcpServers</code> config loading (<code>MCPClientConfigPolicy</code>, <code>load_mcp_servers_config</code>, <code>load_client_group</code>), collision-checked <code>ClientGroup</code> aggregation, and client OAuth 2.1 (<code>OAuthClientProvider</code>, <code>OAuthClientConfig</code>, <code>OAuthTokenStorage</code>).</p>
    </div>
    <a href="multi-transport-clients.md">Multi-Transport Clients API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="completions-elicitation-and-cli.md">Completions, Elicitation &amp; CLI API</a></h3>
      <p>Pluggable <code>completion/complete</code> callbacks (<code>CompletionRef</code>, <code>CompletionArgument</code>, <code>CompletionContext</code>, <code>CompletionResult</code>, <code>CompletionRegistry</code>, <code>@mcp_completion</code>), declarative MRTR elicitation (<code>Elicit</code>, <code>Resolve</code>, <code>ElicitationResponse</code>, <code>ElicitationDeclinedError</code>), and CLI models (<code>DevServerPlan</code>, <code>InspectReport</code>, <code>HostTargetSpec</code>, <code>InstallPlan</code>, <code>InstallResult</code>).</p>
    </div>
    <a href="completions-elicitation-and-cli.md">Completions, Elicitation &amp; CLI API &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="cli.md">CLI Reference</a></h3>
      <p>Auto-generated reference and practical recipes for <code>litestar mcp stdio</code>, <code>litestar mcp bridge</code>, <code>litestar mcp export-tool-spec</code>, <code>dev</code>, <code>inspect</code>, <code>install</code>, <code>list-tools</code>, <code>list-resources</code>, <code>list-skills</code>, and <code>run</code>.</p>
    </div>
    <a href="cli.md">CLI Reference &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3><a href="contributing.md">Contributing Guide</a></h3>
      <p>Local workspace setup, running unit and protocol conformance suites, type-checking and linting gates, and the documentation verification pipeline.</p>
    </div>
    <a href="contributing.md">Contributing Guide &rarr;</a>
  </div>
</div>

## Release History

See the [Changelog](../changelog.md) for release notes, new capabilities, and migration notes across versions `v0.1.0` through `v0.22.3`.

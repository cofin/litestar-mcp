---
title: Changelog
---

# Changelog

All notable `litestar-mcp` changes are summarized here. Entries are grouped by release and focus on user-visible behavior, public API changes, compatibility notes, and protocol fixes.

---

## v0.27.0 (2027-01-01)

### Features

- **Support Litestar 3 alongside Litestar 2.** `litestar-mcp` now runs on both Litestar 2 (`>=2.25.0`) and Litestar 3 from one codebase. Version checks live in `litestar_mcp._compat`, and Litestar 2 helpers load lazily from `litestar_mcp._v2`. Plugins move to `InitPlugin` and `app_config.lifespan`, bind `app` during `Litestar.__init__`, support `Provider.fn` and `TypeDependency` in schemas, and subclass `litestar.di.Dependency` for `Elicit` and `Resolve` on Litestar 3. ([#190](https://github.com/cofin/litestar-mcp/pull/190))
- **Support opt-in `httpx2` alongside `httpx`.** Outbound HTTP defaults to `httpx>=0.29,<1` with an in-repo SSE parser in `litestar_mcp.core.sse_client`. Install the optional `httpx2` extra (excluded from `all`) and set `LITESTAR_MCP_HTTP_BACKEND=httpx2`, or pass an `httpx2` client, transport, or auth instance directly, to use `httpx2` instead.

### Breaking Changes

- **Require Python 3.11 and raise minimum dependency floors.** Dropped Python 3.10 support (`requires-python = ">=3.11"`), raised minimums for `litestar>=2.25.0`, `anyio>=4.10`, and `litestar-queues>=0.21.0`, and moved the `litestar mcp` and `litestar acp` command groups behind the optional `cli = ["click"]` extra with plain-text output when `rich` is absent. ([#190](https://github.com/cofin/litestar-mcp/pull/190))
- **Switch default outbound HTTP from `httpx2` back to `httpx`.** Outbound MCP transports, proxies, OpenAPI imports, OAuth helpers, and streaming model providers now use `httpx` by default. Because `httpx` uses the `certifi` CA bundle instead of OS trust stores, set `SSL_CERT_FILE` when connecting to private endpoints signed by an internal certificate authority.
- **Remove implicit `ContextVar` request helpers.** Removed `get_mcp_request_context` and `current_tool_context`. Accept `MCPRequestContext` or `ToolContext` through dependency injection, or call `MCPRequestContext.from_request(request)` and `confirm_tool_call(..., context=mcp_context)` instead. ([#190](https://github.com/cofin/litestar-mcp/pull/190))
- **Keep runtime dynamic tool registration inside the plugin registry.** `LitestarMCP.register_dynamic_handler` and post-startup `register_tool` register handlers in the plugin registry without calling `app.register()` after app initialization. ([#190](https://github.com/cofin/litestar-mcp/pull/190))
- **Require an explicit `QueueService` in `QueuedTurnManager.enqueue_turn`.** Removed the silent `Task.enqueue()` fallback when `queue_service` is `None`; `enqueue_turn` now raises `ImproperlyConfiguredException`.
- **Remove unused exports and legacy workflow dependency parameters.** Removed `NotCallableInCLIContextError`, the `execute_handler` alias (use `execute_tool`), `UIAction`, `WorkflowNode.dependencies`, `DynamicWorkflow.get_ready_nodes`, `DynamicWorkflow.add_node(..., dependencies=...)` (use `Edge` or `add_edge`), `QUEUES_INSTALLED`, `get_queues_module`, `run_agent_turn_task`, `litestar_mcp.utils.expand_template`, `litestar_mcp.utils.handler_signature.parameter_aliases`, and `DEFAULT_TYPE_ENCODERS` / `TypeEncodersMap` from `litestar_mcp.core.serialization.__all__`.

### Changed

- **Use `BoundedInMemoryTaskStore` by default in `acp_to_a2a`.** The ACP-to-A2A bridge now applies `A2AConfig.max_tasks` and `A2AConfig.task_ttl_seconds` by default, matching `agent_to_a2a`.
- **Declare `DELETE /acp` as `204 No Content` in OpenAPI.** `ACPHTTPController.handle_delete` now declares `status_code=204` (`Response[None]`) instead of `200`.
- **Share outbound URL checks across OAuth discovery and MCP transports.** `litestar_mcp.mcp.auth.security.validate_outbound_url` and `resolve_and_validate_url` now delegate to `litestar_mcp.mcp._network` and raise `URLPolicyError` (a `ValueError` subclass).
- **Modernize packaging, tooling, and CI actions.** Switched `pyproject.toml` to PEP 639 license metadata with `hatchling>=1.27`, replaced `pyright` with `zuban` alongside `mypy`, and bumped `codecov/codecov-action` from `7.1.1` to `7.2.0` ([#178](https://github.com/cofin/litestar-mcp/pull/178)) and `amannn/action-semantic-pull-request` from `6.1.4` to `6.1.5` ([#189](https://github.com/cofin/litestar-mcp/pull/189)).

### Bug Fixes

- **Fix custom request classes, DTO input schemas, and status-code exception handlers on tool calls.** Internal tool execution now instantiates the handler's `request_class`, honors status-code exception handlers, filters DTO-excluded, read-only, private, renamed, and partial fields from generated tool schemas, caps fallback `MemoryStore` instances, and manages `app.lifespan()` in a dedicated task inside `ASGIStreamingTransport` on Litestar 3. ([#190](https://github.com/cofin/litestar-mcp/pull/190))
- **Validate `call_next` arity in transform invocation pipelines.** Misconfigured transforms calling `call_next` with the wrong argument count now raise `TypeError` instead of binding shifted arguments.

### Documentation

- **Simplify `README.md` and refresh installation guides.** Streamlined the landing README quickstart and extras table, and documented `httpx`, opt-in `httpx2`, `SSL_CERT_FILE`, and the `cli` extra across the installation docs.

---

## v0.26.0 (2026-12-22)

### Features

- **Serve A2A 0.3 clients.** `LitestarA2A` now answers A2A 0.3 requests on the same URLs as A2A 1.0, over JSON-RPC and HTTP+JSON. Platforms that still use 0.3 can call an existing agent without extra configuration. The public agent card adds the 0.3 fields and keeps its 1.0 interfaces. Requests without an `A2A-Version` header are treated as 0.3, as the A2A specification requires. `A2AConfig.context_builder` receives 1.0 method names for both versions. ([#175](https://github.com/cofin/litestar-mcp/issues/175))
- **Verify opaque Google and OpenID Connect access tokens.** Added `TokenInfoVerifier`, which looks up a token at a provider `tokeninfo` or `userinfo` endpoint. It checks `aud` or `azp`, `exp`, `iss`, and `sub`, with optional verified-email and caching settings. `google_oauth_provider` and `OAuthProxyService` returned tokens that no built-in verifier could check. ([#177](https://github.com/cofin/litestar-mcp/issues/177))
- **Trace A2A requests with OpenTelemetry.** Added `A2AConfig.telemetry`, which takes the same `TelemetryConfig` as `MCPConfig`. `agent_to_a2a` and `acp_to_a2a` accept `telemetry` too, and `build_a2a_plugins` supplies the SDK plugins for a request handler that you create. ([#165](https://github.com/cofin/litestar-mcp/issues/165))
- **List task support for MCP `2025-11-25` clients.** `tools/list` includes `execution.taskSupport` for tools marked `"optional"` or `"required"` when tasks are enabled. ([#174](https://github.com/cofin/litestar-mcp/issues/174))

### Changed

- **Use the standard task format on MCP `2025-*`.** Clients on these versions now receive the task objects that the `2025-11-25` specification defines. `2026-07-28` payloads are unchanged. Clients that read the old format need these updates: ([#174](https://github.com/cofin/litestar-mcp/issues/174))
    - `tools/call` returns the new task inside `task`, and only when the call includes a `task` parameter or the client declares the `io.modelcontextprotocol/tasks` extension.
    - `tasks/get` and `tasks/list` use `ttl` and `pollInterval`. Read the final output from `tasks/result`, which now waits until the task finishes. `MCPStreamableHTTPClient` and the stdio bridge wait for it without a read timeout.
    - A task whose tool result has `isError` is reported as `failed`.
    - `task.ttl` sets the task lifetime, capped by `MCPTaskConfig.max_ttl_ms`.
    - `tasks/cancel` returns the cancelled task, or error `-32602` if it already finished.
    - Calling a `"required"` tool without `task` returns `-32601`. On `2025-11-25`, sending `task` to a tool that does not support it returns the same error.
- **Require `a2a-sdk` 1.4.1 or later.** The `a2a` and `all` extras raise their minimum from `a2a-sdk>=1.1.4`. ([#176](https://github.com/cofin/litestar-mcp/pull/176))

### Bug Fixes

- **Keep MCP `2025-*` requests on their own version.** `initialize`, requests with a `2025-*` version header, and session requests are no longer rejected as `2026-07-28` when `params._meta` contains `io.modelcontextprotocol/*` keys. The stdio bridge also sends `initialize` as a `2025-*` handshake in that case. ([#172](https://github.com/cofin/litestar-mcp/issues/172))
- **List only the dependency parameters that a handler uses.** Parameters from app, router, and controller dependencies no longer appear in `tools/list`, `prompts/list`, or `export-tool-spec` when the handler does not use that dependency. ([#173](https://github.com/cofin/litestar-mcp/issues/173))
- **Run tools from mounted servers and CodeMode scripts inline.** Clients that support tasks previously received a task from a mounted server that they could not read, and `execute_code` scripts received a task instead of the tool output. Both now return the tool output on every protocol version. ([#176](https://github.com/cofin/litestar-mcp/pull/176))
- **Stop tasks that are cancelled while they start.** An in-process task cancelled before its runner was attached no longer keeps running. ([#176](https://github.com/cofin/litestar-mcp/pull/176))
- **Call A2A 0.3 agents through a shared HTTP client.** `a2a_to_tools` no longer forces `A2A-Version: 1.0`, so the SDK sends the version of the interface it selects from the remote card. ([#176](https://github.com/cofin/litestar-mcp/pull/176))

---

## v0.25.1 (2026-12-21)

### Bug Fixes

- **Surface truncation errors and thought tokens in `LlmClassifier`.** `ClassifierResponse` adds optional `thought_tokens` and `finish_reason` fields. `LlmClassifier.classify()` populates both fields and includes `thought_tokens` in `raw_usage` when reported. When a model stops with `MAX_TOKENS`, `max_tokens`, or `length`, `LlmClassifier` raises `ProviderStreamError` with the finish reason and token counts instead of reporting generic invalid JSON. `ProviderStreamError` adds an optional `finish_reason` attribute, and `ProviderTransport` appends it to incomplete-stream error messages. `GoogleProvider` marks `MAX_TOKENS` as incomplete across streaming, non-streaming, and deferred candidate responses. It yields the final usage delta, withholds partial tool calls and replay state, and then raises `ProviderStreamError`. ([#170](https://github.com/cofin/litestar-mcp/issues/170))

### Changed

- **Update CodeQL GitHub Actions.** Bumped `github/codeql-action/init` and `github/codeql-action/analyze` from `v4.39.5` to `v4.39.7`. ([#162](https://github.com/cofin/litestar-mcp/pull/162), [#167](https://github.com/cofin/litestar-mcp/pull/167))

---

## v0.25.0 (2026-12-17)

### Features

- **Add structured decision classifiers.** Added `Classifier`, `Choice`, `Binary`, `Score`, `ChoiceAnswer`, `BinaryAnswer`, `ScoreAnswer`, `RefusalAnswer`, `ClassifierResponse`, `GeminiDecisionsClassifier`, `OpenAIDecisionsClassifier`, `TypesafeDecisionsClassifier`, and `LlmClassifier` in `litestar_mcp.agent.classifiers` with lazy exports on `litestar_mcp.agent`. Adapters run over the shared `httpx2` `ProviderTransport`, validate response shapes, and return `RefusalAnswer` for malformed entries while raising `ProviderStreamError` on invalid envelopes. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Add service tiers, model capabilities, generation options, and failover.** Added `ServiceTier` (`"flex"`, `"standard"`, `"priority"`, `"deferred"`), `ModelCapabilities`, `GenerationOptions`, and `FallbackModelProvider` in `litestar_mcp.agent.models` while keeping the 3-keyword `ModelClient.stream_turn()` contract compatible. `FallbackModelProvider` fails over on HTTP `429`/`500`/`502`/`503`/`504`/`529` and connection errors strictly before the first delta is emitted. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Add event-driven graph workflows, retries, interrupts, and durable pause/resume.** Upgraded `DynamicWorkflow` and `WorkflowEngine` with `Edge`, `DEFAULT_ROUTE`, `RouteDecision`, cycle guards, `ClassifierNode`, `JoinNode` (including `allow_failed=True`), `ToolNode`, `RetryConfig`, `RequestInput` interrupts (`rerun_on_resume`), nested workflows, `parallel_worker`, `WorkflowEvent` streaming, cooperative cancellation, and `SpanManager` spans. Extended `DurableWorkflowEngine` and `WorkflowStore` with `RunStatus` values `"paused"` and `"cancelled"`, `WorkflowInterrupt`, `WorkflowRun.node_names`, `WorkflowRun.resolving_interrupts`, `NodeRecord.interrupt_id`, `WorkflowStore.restore_interrupts()`, `DurableWorkflowEngine.resume()`, `DurableWorkflowEngine.cancel()`, module-qualified schema registration, and attempt-scoped retry keys. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Add agent execution modes, composable runtime hooks, and buffered scoped sessions.** Added `Agent.mode` (`"chat" | "task" | "single_turn"`), `FINISH_TASK_TOOL_NAME`, `Agent.as_tool()`, multimodal `ContentPart` messages, and `RuntimeHook` (`HookContext`, `HookSuppress`, `ModelHookRequest`) with built-in hooks in `litestar_mcp.agent.hooks` (`ClassifierToolGate`, `ReflectAndRetryHook`, `ToolCallIntegrityHook`, `ContextFilterHook`, `CompactionHook`, `OutputScreeningHook`, `ModelConsultTool`). Added `BufferedSessionStore`, `SessionSnapshot`, `SessionRevisionConflictError`, `SessionStateError`, `:state:user:` scoped state keys, optimistic revision checks, and turn rewind in `litestar_mcp.agent.sessions`. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Add zero-SDK `GoogleProvider` and upgrade model providers.** Added `GoogleProvider` in `litestar_mcp.agent.providers.google` (Developer API, Vertex AI, and Interactions API over `httpx2` with validated Vertex hosts and regions) and updated `GoogleGenAIClient`, `AnthropicProvider`, `OpenAIProvider`, `AzureOpenAIProvider`, `OpenAICompatibleProvider`, `OpenRouterProvider`, `BedrockProvider`, and `OllamaProvider` with `ServiceTier`, structured output, prompt caching, HTTP `529` handling, multimodal parts, and `aclose()`. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Add A2A streaming, outbound A2A tools, MCP bridge modes, skill parsing, and environments.** Added `FileUriPolicy`, `FileUriPolicyError`, and `BoundedInMemoryTaskStore` in `litestar_mcp.a2a`, streaming `agent_to_a2a` (default `streaming=True`), and outbound `a2a_to_tools()`. Added `agent_to_mcp(mode="tool")` (preserving default `mode="catalog"`), `workflow_to_mcp()`, `output_schema` size limits (`DEFAULT_MAX_OUTPUT_SCHEMA_CHARS = 16_384`) on `mcp_to_tools()`, `load_skill_from_markdown()` in `litestar_mcp.mcp.skills`, and `AgentEnvironment`, `EnvironmentScope`, `EnvironmentAccessError`, and `LocalEnvironment` in `litestar_mcp.agent.environment`. ([#166](https://github.com/cofin/litestar-mcp/pull/166))

### Changed

- **Update default models across providers and classifiers.** Set `GoogleGenAIClient` and `GoogleProvider` to `gemini-4-hydrogen`, `AnthropicProvider` to `claude-sonnet-5-5`, `BedrockProvider` to `global.anthropic.claude-sonnet-5-5`, `OpenAIProvider` and `AzureOpenAIProvider` to `gpt-6.2-sol`, `OpenRouterProvider` to `google/gemini-4-hydrogen`, `OllamaProvider` to `gemma4`, and `OpenAICompatibleProvider` per-profile defaults (`openai`: `gpt-6.2-sol`, `groq`: `openai/gpt-oss-120b`, `deepseek`: `deepseek-flash`, `mistral`: `mistral-large-latest`, `xai`: `grok-4.7`, `openrouter`: `google/gemini-4-hydrogen`; `vllm` requires an explicit model). Set classifier defaults to `gemini-decision-2` (`GeminiDecisionsClassifier`), `gpt-6-luna` (`OpenAIDecisionsClassifier`), and `jev-latest` (`TypesafeDecisionsClassifier`). ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Upgrade locked dependencies and pre-commit hooks.** Refreshed `uv.lock` (including `google-genai`, `litestar-queues`, `pyyaml`, `mypy`, `ruff`, and `zensical`) and updated `ruff-pre-commit` from `v0.17.7` to `v0.17.8`. ([#166](https://github.com/cofin/litestar-mcp/pull/166))

### Bug Fixes

- **Fix diamond-merge skips, workflow resume state, and interrupt recovery.** Updated `should_skip()` to evaluate declared dependencies and explicit incoming edges together so untaken branches do not skip active merges, preserved paused child state during nested `rerun_on_resume=True` runs, rebuilt durable pending interrupts from node-owned records and `resolving_interrupts` without racing run writes, deferred `delete_interrupt` failures to TTL expiry, and rejected ambiguous unqualified workflow schema names. ([#166](https://github.com/cofin/litestar-mcp/pull/166))
- **Enforce turn deadlines, deferred unary calls, output screening, and regular-file skill reads.** Added `HookContext.deadline` for async hooks and anonymous session lookups, ran `after_run` before emitting `complete`, enforced `stream=False` / `background=False` for non-streaming `service_tier="deferred"` turns, extended `OutputScreeningHook` to screen `finish_task` outputs and replay payloads, added per-task lock reentry tracking to `BufferedSessionStore`, mapped non-completed `workflow_to_mcp()` runs to HTTP `409` `MCPToolErrorResult`, omitted progress `total` on cyclic graphs, and checked `stat.S_ISREG` via `lstat()` with `os.O_NONBLOCK` when reading skill files. ([#166](https://github.com/cofin/litestar-mcp/pull/166))

### Documentation

- **Add model provider reference and update agent runtime guides.** Added `docs/reference/model-providers.md`, updated `zensical.toml`, `docs/reference/agents-and-workflows.md`, `docs/reference/index.md`, `docs/agents/index.md`, `docs/agents/runtime-and-budgets.md`, and `docs/examples/snippets/observability_telemetry.py` to cover providers, modern default models, classifiers, workflow scheduling, hooks, and durable interrupt recovery. ([#166](https://github.com/cofin/litestar-mcp/pull/166))

---

## v0.24.1 (2026-12-14)

### Bug Fixes

- **Avoid requiring an active event loop inside synchronous `LitestarMCP.on_startup`.** `SubscriptionManager.start()` now checks `asyncio.get_running_loop()` before scheduling its broker task and defers fan-out startup until an event loop runs during ASGI lifespan or stream registration. Calling `LitestarMCP.on_startup()` outside an event loop no longer raises `RuntimeError` or emits an unawaited coroutine `RuntimeWarning`, and repeated startup calls unregister any prior `mcp_router_invalidation_callback`. ([#163](https://github.com/cofin/litestar-mcp/issues/163))

---

## v0.24.0 (2026-12-12)

### Features

- **Add `exclude_skills` filtering on `FilesystemSkillSource` and `MCPSkillsConfig`.** Added `exclude_skills: Collection[str] = frozenset()` to `FilesystemSkillSource` (exposed via a read-only `exclude_skills` property) and `MCPSkillsConfig`, forwarded by `SkillCatalog.from_config()`. Excluded skill folders are skipped before scanning, hashing, or duplicate-name checks across roots so internal agents and public MCP endpoints can share a skills directory without wrapper subclasses. ([#160](https://github.com/cofin/litestar-mcp/issues/160))
- **Add public tracer reconfiguration and dynamic `provider_factory` refresh on `SpanManager`.** Added `SpanManager.configure_tracer()` supporting direct tracer injection, provider or `provider_factory` replacement, `tracer_name` updates, enable/disable toggling, and parameterless refresh against the global OpenTelemetry trace provider, alongside dynamic `provider_factory` re-evaluation and a public `TelemetryMiddleware.span_manager` property. ([#160](https://github.com/cofin/litestar-mcp/issues/160))
- **Add optional `litestar-asyncapi` SSE metadata and public `ChannelsPlugin` broker topic controls.** Added an optional `ASYNCAPI_INSTALLED` typing facade in `litestar_mcp.core.typing` (zero runtime dependency on `litestar-asyncapi`), annotated MCP (`GET`/`POST`) and A2A streaming handlers as `ServerSentEvent` with opt-in `opt["asyncapi"]` `send` metadata when `include_in_schema=True` (honoring `enable_get_sse` and explicit `route_opt["asyncapi"]` overrides), and exported `MCP_SUBSCRIPTION_BROKER_CHANNEL` plus configurable `SubscriptionManager.broker_channel`. ([#159](https://github.com/cofin/litestar-mcp/issues/159))

### Documentation

- **Document skill exclusions, tracer reconfiguration, broker channel visibility, and AsyncAPI pairing.** Updated `docs/learn/skills.md`, `docs/security/observability.md`, `docs/security/deployment.md`, and `docs/reference/index.md` for `exclude_skills`, `SpanManager.configure_tracer()`, `MCP_SUBSCRIPTION_BROKER_CHANNEL`, and `litestar-asyncapi` integration. ([#159](https://github.com/cofin/litestar-mcp/issues/159), [#160](https://github.com/cofin/litestar-mcp/issues/160))

---

## v0.23.0 (2026-12-10)

### Features

- **Add Agent Client Protocol (ACP `protocolVersion: 1`) server plugin and CLI.** Added `LitestarACP`, `ACPConfig`, `ACPMCPServerPolicy`, `ACPService`, `ACPConnection`, `ACPSessionIndex`, `ACPSessionMetadata`, and `run_acp_stdio` in `litestar_mcp.acp`, with lazy root re-exports `ACPConfig` and `LitestarACP`. The plugin serves any `Agent`, `AgentGroup`, or `AgentRuntime` over native WebSockets (`/acp`), `stdio` (`litestar acp stdio`), and opt-in Streamable HTTP (`ACPConfig.enable_http_transport=True`, `ACPHTTPConnectionManager`, `Acp-Connection-Id`, `Acp-Session-Id`).
- **Add Python `ACPClient`, fail-closed handlers, stdio-to-WebSocket bridge, and authenticated proxy.** Added `ACPClient` (`from_connection`, `from_subprocess`, `from_websocket`), `WorkspaceFilesystemHandler`, `SubprocessTerminalHandler`, `run_acp_bridge`, `run_acp_ws_bridge`, `ACPProxyController`, and `ACPProxyConfig`. Also added the `litestar acp bridge` CLI command plus the optional `litestar-mcp[acp]` (`websockets>=15.0`) extra.
- **Add ACP protocol bridges and `AgentRuntime` turn hooks.** Added `agent_to_acp`, `acp_to_tools`, and `acp_to_a2a` in `litestar_mcp.agent.bridges.acp`. Extended `TurnRequest` with `extra_tools`, `agent_name`, mid-turn `approval_handler` (`ToolApprovalDecision`), and cooperative `cancel_event` (`TurnCancelledError`) without mutating shared `Agent.tools`.
- **Add OAuth 2.1 resource server, proxy, JSON-RPC middleware, OpenTelemetry wiring, and readiness validator.** Added `OAuthAuthConfig`, `OAuthMetadataConfig`, `TokenVerifier` (`StaticTokenVerifier`, `IntrospectionTokenVerifier`, and lazy `JWTVerifier` behind `litestar-mcp[oauth]`), `OAuthProxyService`, and router-scoped `MCPOAuthMiddleware` serving RFC 9728 protected resource metadata (`/.well-known/oauth-protected-resource`) and enforcing `401`/`403` `WWW-Authenticate` Bearer challenges. Added composable `JSONRPCMiddleware` on `JSONRPCRouter` and `MCPMiddleware` built-in policies (`ResponseCachingMiddleware`, `RateLimitingMiddleware`, `RetryMiddleware`, `ErrorHandlingMiddleware`, `TimingMiddleware`, `LoggingMiddleware`, `TelemetryMiddleware` over `SpanManager`), plus `validate_mcp_readiness` and `litestar mcp validate`.
- **Add A2UI v1.0 extensions, native dual UI surface builder, and AI Studio Build exporter.** Added `A2UIConfig`, `A2UIMessage`, `a2ui_tool_meta`, and `a2ui_tool_result` alongside A2UI v1.0 A2A extension support (`A2AConfig.a2ui`). Also added `UISurface` (emitting both A2UI v1.0 messages and an XSS-safe SEP-1865 HTML `ui://` fallback), `export_aistudio_project`, and `litestar mcp export-aistudio`.
- **Add layered server composition, component versioning, OpenAPI import, and multi-transport MCP clients.** Added `Provider` (`LocalProvider`, `MountedServerProvider`, `ProxyProvider`, `ScopedProvider`), reversible `Transform` pipelines (`Namespace`, `ToolTransform`, `Visibility`, `VersionFilter`, AST-sandboxed `CodeMode`), `version=` support across primitives, `MCP.mount()`, `create_proxy` with fail-closed `OutboundURLPolicy` and `HeaderForwardingPolicy`, and `OpenAPIProvider` / `MCP.from_openapi()`. Added unified outbound `MCPClientTransport` (`StreamableHTTPTransport`, `StdioClientTransport`, `LegacySSEClientTransport`, `ClientGroup`, `load_mcp_servers_config`, and `OAuthClientProvider`), and updated `mcp_to_tools()` and `discover_mcp_tools()` to accept any `MCPClientTransport`.
- **Add pluggable completions, owner-indexed task listing, declarative elicitation, and MCP developer CLI.** Added `CompletionRegistry` and `@mcp_completion` / `@mcp.completion` replacing the `completion/complete` stub with 100-item capping and `capabilities.completions`. Added owner-indexed `MCPTaskStore.list_tasks()` and `MCPTaskStore.get_result()`, `MCPTaskConfig.max_tasks_per_owner`, dual-era `tasks/list` and `tasks/result` on `2025-*` transports (preserving `-32601` in `2026-07-28`), and declarative `Annotated[T, Elicit(...)]` / `Annotated[T, Resolve(fn)]` parameters over `RequestStateManager`. Populated `litestar_mcp.cli` with `litestar mcp dev`, `litestar mcp inspect`, and `litestar mcp install`.

### Documentation

- **Add ACP guide, runnable examples, and API reference.** Added `docs/agents/acp.md`, `docs/reference/acp.md`, and `docs/examples/acp/main.py` covering WebSocket, `stdio`, client, proxy, bridge, and opt-in Streamable HTTP configurations.
- **Add OAuth, middleware, A2UI, and AI Studio documentation.** Added `docs/reference/oauth-and-middleware.md`, `docs/reference/ui-and-aistudio.md`, `docs/learn/generative-ui-and-aistudio.md`, and `docs/examples/snippets/a2ui_dual_surface.py`, and updated `docs/security/authentication.md`, `docs/security/observability.md`, and the generated CLI reference.
- **Add server composition, multi-transport client, completions, elicitation, and CLI documentation.** Added `docs/reference/composition-and-openapi.md`, `docs/reference/multi-transport-clients.md`, `docs/reference/completions-elicitation-and-cli.md`, `docs/learn/composition-and-openapi.md`, `docs/learn/multi-transport-client.md`, `docs/learn/completions-and-elicitation.md`, and `docs/examples/snippets/completions_and_elicitation.py`, and updated `docs/reference/cli.md`, `docs/queues/mcp-tasks.md`, and the generated CLI reference.

---

## v0.22.3 (2026-12-09)

### Bug Fixes

- **Reset bridge session state before re-initializing.** `_StreamableHTTPBridgeClient.post_message()` now stops any open session SSE stream and clears `_negotiated_version`, `_session_id`, and `_tool_headers` prior to preparing messages and headers on `initialize`, preventing stale headers on protocol version switches or stale session deletion after failed re-initialization. ([#146](https://github.com/cofin/litestar-mcp/issues/146))
- **Omit unnegotiated `MCP-Protocol-Version` headers on legacy `initialize`.** `_StreamableHTTPBridgeClient._mcp_headers()` no longer copies `params.protocolVersion` or active session IDs onto legacy `initialize` requests, allowing `MCPHandlerService.initialize()` to negotiate `2026-07-28` or fall back cleanly from newer client protocol versions. ([#147](https://github.com/cofin/litestar-mcp/issues/147))
- **Validate `2xx` JSON responses and suppress notification response writes in the stdio bridge.** `_StreamableHTTPBridgeClient._send_post()` raises `RuntimeError` when a `2xx` `application/json` payload is not a JSON-RPC 2.0 object, and `_send_post()` and `_consume_sse_response()` skip writing response envelopes to `stdout` when `request_id` is `None`. ([#148](https://github.com/cofin/litestar-mcp/issues/148))

---

## v0.22.2 (2026-12-08)

### Features

- **Infer read-only tool annotations for HTTP `QUERY` handlers.** `infer_http_method_annotations()` now maps RFC 10008 `QUERY` routes (including combined `GET`/`HEAD`/`QUERY` handlers) to `readOnlyHint: True`, `destructiveHint: False`, and `idempotentHint: True` while leaving mixed safe/unsafe method sets uninferred. ([#144](https://github.com/cofin/litestar-mcp/issues/144))

### Documentation

- **Migrate authentication middleware examples and guides to `ASGIMiddleware`.** Updated `docs/security/authentication.md`, `docs/security/index.md`, `docs/learn/tools.md`, `docs/agents/multi-tenancy.md`, `docs/examples/snippets/auth_middleware.py` (`ApiKeyAuthenticationMiddleware`), `docs/examples/a2a_application/main.py` (`DemoAuthentication`), and `docs/examples/notes/shared/auth.py` (`IAPAuthenticationMiddleware`, `build_iap_auth_middleware`) from `DefineMiddleware(AbstractAuthenticationMiddleware)` to `litestar.middleware.ASGIMiddleware` for compatibility across Litestar 2.15+ and Litestar 3. ([#144](https://github.com/cofin/litestar-mcp/issues/144))

---

## v0.22.1 (2026-12-08)

### Bug Fixes

- **Dispatch standalone `@mcp.tool()` inputs as JSON bodies.** `MCP.tool()` now uses the same `_mcp_typed_tool_parameters` JSON-body path as `LitestarMCP.register_tool()`, preserving nested structs, lists, mappings, explicit `None`, empty lists, reserved parameter names, `type_encoders`, and structured validation errors without leaking internal route paths.
- **Isolate and refresh `RequestStateManager` per config.** Scoped request-state managers by `MCPConfig` instance with weak-reference cleanup so separate plugins do not share ephemeral keys or pending caps, and updating `MCPConfig.tool_request_state` updates the cached manager cleanly.
- **Canonicalize request-state argument numbers and serialization.** `RequestStateManager.bind()` normalizes finite integer-valued floats (`10.0` / `10`, `-0.0` / `0`), keeps booleans distinct from integers, and rejects non-finite floats (`NaN`, `Infinity`). `RedisRequestStateStore` and `RequestStateManager` now serialize via `encode_json` and `decode_json`.
- **Enforce `Mcp-Param-*` headers across aliases and flattened bodies.** `_param_header_error()` resolves wire-name aliases (including `_mcp_param_*` reserved-name aliases) and flattened `data` body fields prior to checking `Mcp-Param-*` headers.
- **Preserve malformed envelopes in `prepare_mcp_request` and echo client protocol version.** Non-mapping `params` or `params._meta` (including explicit `null`) are passed through untouched over stdio so the server returns JSON-RPC `-32602`, and `2025-*` requests with non-object `params._meta` echo the client's `MCP-Protocol-Version` header.
- **Tighten tool, task, and queue configuration contracts.** Direct `execute_tool()` calls preserve unconsumed keys for typed tools so unknown or injected arguments raise `ToolArgumentError`; `_validate_typed_tool_constraints()` uses JSON value equality for `const` (`True != 1`, `False != 0`); `MCPTaskConfig` rejects `executor=True` and unrecognized strings; `TaskDependencyChain.attach()` flattens nested chains so duplicate registration stays idempotent; `_local_call()` validates raw-schema tools; and `QueuedAgentChatController.enqueue_turn()` matches `stream_turn()` owner-channel resolution (`ToolContext._resolve_user_id()`, including `user_id` support and `bool` rejection).
- **Harden streaming model providers.** Fixed `EventStreamDecoder.feed()` `BufferError` on multi-frame chunks ending in a corrupt frame; configured a streaming-safe default timeout (`read=300.0`) on internally created `httpx2.AsyncClient` instances in `ProviderTransport` (with optional `timeout=` override) and preserved SigV4-signed headers case-insensitively; supported zero-argument tool calls on `AnthropicProvider` and `BedrockProvider`; wrapped non-object `ToolResult.content` and set `status: "error"` in `BedrockProvider._transcript()` while rejecting empty `call_id`s; restricted ambient AWS credential lookup on `BedrockProvider` to official region-matched `bedrock-runtime` endpoints and rejected empty `api_key=""`; resolved `BedrockProvider.replay_key` from the effective region and normalized base URL; switched `_percent_decode()` to `urllib.parse.unquote_to_bytes()`; preserved prior usage counters when streaming deltas send explicit `null` fields; enforced duplicate `call_id` rejection across `AnthropicProvider`, `OpenAIProvider`, and `BedrockProvider`; guarded `AnthropicProvider` block delta types, `BedrockProvider` duplicate `contentBlockStart` and trailing empty reasoning signatures, `OpenAICompatibleProvider` structured `refusal` parts, and `OpenAIProvider` empty terminal text mismatches.

### Documentation

- Updated `docs/reference/index.md`, `docs/learn/configuration.md`, `docs/learn/tools.md`, and `docs/learn/discovery.md` to list the new request-state exports and `MCPConfig` fields (`allowed_hosts`, `max_subscriptions_per_session`, `tool_request_state`), note `meta is None` on distributed `QueueTaskExecutor` workers, document `MCPConfig.auth` overriding `route_opt["auth"]`, and align cross-principal `Mcp-Session-Id` responses (`404 Not Found`).

---

## v0.22.0 (2026-12-06)

### Features

- **Protect interactive tool state.** `MCPConfig.tool_request_state` enables expiring, single-use continuation handles bound to the caller, tool, and arguments. Use `confirm_tool_call()` to collect explicit approval and `RedisRequestStateStore` to share state across workers. [#138](https://github.com/cofin/litestar-mcp/issues/138)
- **Expose read-only MCP request metadata.** Tools can read client-supplied `params._meta` through `MCPRequestContext.meta`. Inline calls and in-process tasks retain the snapshot. [#137](https://github.com/cofin/litestar-mcp/issues/137)

### Bug Fixes

- **Preserve structured tool inputs.** Synthesized function tools accept nested JSON values while retaining Litestar dependency injection, parameter aliases, defaults, and validation. [#134](https://github.com/cofin/litestar-mcp/issues/134)
- **Preserve scoped queue dependencies.** A queue dependency provider keeps control of its worker lifecycle. Implicit MCP task auto-wiring is disabled for that configuration, and explicit queue conflicts report supported alternatives. [#135](https://github.com/cofin/litestar-mcp/issues/135)
- **Apply the application's CSRF policy.** MCP and A2A routes inherit Litestar's CSRF settings. Applications that need an exemption can set the configured CSRF key in their route options. [#136](https://github.com/cofin/litestar-mcp/issues/136)

---

## v0.21.0 (2026-12-05)

### Features

- **Add `Host` header allowlisting and per-session subscription caps on `MCPConfig`**
  Appended `MCPConfig.allowed_hosts` (supporting exact case-insensitive `host`, `host:port`, and `hostname:*` / `[::1]:*` patterns, rejecting unmatched `Host` headers with HTTP `403` across `POST`, `GET`, and `DELETE` endpoints) and `MCPConfig.max_subscriptions_per_session` (default `1024`, enforced in `MCPSessionStore.add_subscription` and `subscriptions/listen` filter arrays) while preserving `MCPConfig` positional field compatibility.

- **Separate trusted dependency resolution in `Tool.execute` and add `context_builder` / `store_ttl_seconds` options**
  Added keyword-only `resolved_dependencies` to `Tool.execute` so `build_controller_tool_handler` and `build_tool_route_handler` pass Litestar-resolved `NamedDependency` values separately from caller arguments; caller arguments matching injected DI or context parameter names are rejected with `ToolArgumentError`. Added `agent_to_a2a(..., context_builder=...)`, `QueueTaskExecutor.has_principal_loader`, `DurableWorkflowEngine(..., store_ttl_seconds=...)` (defaulting above `run_timeout_seconds + watchdog_interval`), `QueuedTurnRequest`, `cached_mcp_header_fields_for_handler`, `validate_output_schema_arg`, and `handler_tags`.

### Bug Fixes

- **Harden MCP transport, principal snapshots, skills, and schema validation**
  - Updated `_request_subject` in `litestar_mcp.mcp.routes` to resolve `Principal`-style objects (`account_id`, `subject`, nested `.user`) and `SecurityContext.principal`, skipping empty or whitespace-only identifiers.
  - Stripped `"__"`-prefixed keys from serialized user mappings in `extract_principal_snapshot` (`litestar_mcp.mcp.tasks`).
  - Defaulted `_StreamableHTTPBridgeClient` (`litestar_mcp.mcp.bridge`) to `follow_redirects=False`, validated remote `x-mcp-header` names against RFC 9110 tokens across `client.py` and `bridge.py`, added cyclic-cursor detection and page caps to pagination loops (`_paginate` / `_load_tool_headers`), discarded finished subscription IDs, and guarded unhashable stdin request IDs.
  - Made missing and cross-owner `taskIds` in `subscriptions/listen` return the same HTTP `400` / `-32602` error, made `_make_subscription_authorizer` return `False` for non-string URIs, encoded leading/trailing whitespace in `encode_mcp_header_value`, rejected overlapping base64 sentinels in `decode_mcp_header_value`, and awaited cancelled stream tasks during SSE cleanup.
  - Rejected YAML aliases (`_NoAliasSafeLoader`), symlinks (via `os.O_NOFOLLOW` bounded reads and root containment checks), and control / `?` / `#` URI characters in `litestar_mcp.mcp.skills`.
  - Memoized header-free `$defs` targets and bounded depth/visits in `iter_mcp_header_fields`, supported scalar `$ref` `x-mcp-header` targets and JSON Schema 2020-12 list-valued `type` in `validate_mcp_header_schema`, fixed rename collisions in `hoist_definitions`, applied RFC 6901 unescaping consistently, and switched `cached_schema_for_handler` / `cached_output_schema_for_handler` to weak-key caches.
  - Replaced per-call path regex compilation in `litestar_mcp.mcp.executor` with a single-pass callback (avoiding backslash escapes and second-order placeholder expansion), percent-encoded non-ASCII `raw_path`, omitted `None`-valued optional query parameters, excluded `content-encoding`/`transfer-encoding` from synthetic scopes, and handled non-JSON `Response` exception handlers properly.
  - Enforced `str` validation on `name` and `taskId` in `MCPHandlerService`, marked `TaskRecord` failed when `executor.submit`/`resume` raises, suppressed `TaskLookupError` on shielded cancellations, enforced `should_include_handler` in `run_task_attempt`, skipped `litestar://openapi` when `openapi_config is None` or excluded, capped `image`/`audio`/`resource` blobs before decoding in `litestar_mcp.mcp.content`, treated `mcp_tool=False`/`None`/`""` as opt-outs in `LitestarMCP`, fixed recursive `$ref` descent and `uniqueItems` scaling in `_validate_json_schema_node`, and switched `MCPSessionStore` IDs to `secrets.token_urlsafe(32)`.
  - Validated object `params` and explicit `null` `id` presence in `parse_request`, canonical ASCII-digit base64 in `decode_cursor`, non-empty percent-encoded tenant/user keys and `None`/string `roles`/`scopes` handling in `ToolContext`, non-bool finite timeouts in `MCPConfig`/`MCPTaskConfig`/`MCPSkillsConfig`/`TurnBudget`/`validate_stream_cleanup_timeout`, `FromComponent` Dishka dependency keys in `_dishka_dependency_key`, `ForwardRef` unions in `_unwrap_annotated`, `is_attrs_schema` class checks, and PEP 649 annotation reads.
  - Standardized unexpected internal errors across `execute_tool_calls`, `AgentRuntime.produce`, `prompts_get`, `error_mapping`, and `_get_skill_prompt` to log full details server-side and return sanitized error types on the wire.

- **Fix agent runtime, A2A bridge, and `litestar-queues` execution edge cases**
  - Fixed `emit_agent_frame` in `litestar_mcp.queues.bridge` to prefer `await channels.wait_published(...)` and handle synchronous `ChannelsPlugin.publish()`.
  - Scoped `agent_turn_channel` by caller owner across `emit_agent_frame`, `_run_agent_turn_body`, and `QueuedAgentChatController.stream_turn`, generated `turn_id` server-side via typed `QueuedTurnRequest`, pumped subscriber events via `start_stream` so idle pings do not close the stream, and checked terminal frame types before skipping `Last-Event-ID`.
  - Defaulted `AgentChatController.allow_client_dynamic_context` and `QueuedAgentChatController.allow_client_dynamic_context` to `False` so client-supplied `dynamic_context` is ignored unless explicitly opted in.
  - Restricted `transfer_to_agent` transitions in `AgentRuntime` to `AgentGroup.coordinator` with a successful `ToolResult`, eliminated the unbounded `math.inf` stream buffer in `AgentRuntime.run_turn`, passed `ToolCall`/`ToolResult` directly without dict round-trips, bounded lock/compaction/`aclose()` waits, closed OpenTelemetry spans in `finally`, and suppressed excess `tool_call` SSE frames past `max_tool_calls`.
  - Kept unauthenticated A2A tenants under `anonymous:<tenant>` in `_default_owner_resolver`, checked `is_authenticated` on mapping principals, derived `ToolContext` directly from `call_context` in `_BridgeAgentExecutor`, added per-task cancellation scopes, rejected conflicting `params.tenant` vs URL path `{tenant}` in `LitestarA2A`, switched `_HttpJsonTransport` to `a2a.utils.errors.InternalError` and `proto_utils.parse_lenient`, hardened `_validate_card` / `_LitestarUser` / `validate_version`, and prevented `agent_to_mcp` from overwriting guarded `SkillController` routes.
  - Failed `run_mcp_tool_task` closed when a configured `principal_loader` returns `None` or raises for an authenticated `owner_id`.
  - Reference-counted per-session locks in `MemorySessionStore` and `LitestarStoreSessionStore` to eliminate leaks and eviction races, percent-encoded `LitestarStoreSessionStore` keys, cached `google.genai.types` inside `GoogleGenAIClient._ensure_client`'s `ImportError` guard, honored distinct `node.agent` targets in `WorkflowEngine.execute_node`, validated `DurableWorkflowEngine` timing bounds, skipped `execute_node` on terminal runs, and switched `WorkflowStore` to `litestar_mcp.core.serialization` and `anyio.create_task_group()`.

### Changed

- **Simplify internal helpers and improve hot-path performance**
  Deduplicated internal helpers across `app.py`, `plugin.py`, `registry.py`, `routes.py`, `service.py`, `tool_handlers.py`, `cli.py`, `client.py`, `executor.py`, `schema_builder.py`, `core/sse.py`, `core/tools.py`, `utils/__init__.py`, and `agent/bridges/mcp.py`; bounded `_SCHEMA_SERIALIZERS` and `SubscriptionManager._session_log_levels`; added `frozenset` subscription indexes and lock-free `MCPTaskStore` reads; switched `_iter_stdin_lines` to `bytearray`; removed unused `AI_*` constants from `core/observability/semantics.py` and the `NamedDependency` re-export from `litestar_mcp.queues`.

- **Update locked dependencies**
  Refreshed `uv.lock` dependencies (including `a2a-sdk`, `cryptography`, `google-genai`, `httpx`, `httpx2`, `litestar-queues`, `msgspec`, `opentelemetry-api`, `sqlspec`, `uvicorn`, and `zensical`).

---

## v0.20.2 (2026-11-23)

### Bug Fixes

- **Emit `structuredContent` for JSON object tool results without declaring an `outputSchema`** (closes [#118](https://github.com/cofin/litestar-mcp/issues/118))
  Updated `_build_tool_result` in `litestar_mcp.mcp.service` so any successful `tools/call` whose decoded response body is a JSON object (`dict`, including serialized `msgspec.Struct`, `@dataclass`, `TypedDict`, `pydantic.BaseModel`, and `type_encoders` objects, as well as `*+json` responses and background MCP tasks) emits both `structuredContent` and the existing JSON `content[0].text` block even when no `outputSchema` is declared or when `output_schema=False` is set. Errors (`isError: true`), JSON arrays, scalar values, plain text and binary responses, raw content-block dictionaries, and explicit `MCPToolResult(content=...)` results with unset `structured_content` remain without `structuredContent`. Declared object `outputSchema` tools continue to enforce the strict non-object runtime error check. Callers using `MCPStreamableHTTPClient.call_tool` against dict-returning tools without an `outputSchema` now receive the decoded `dict` directly via `structuredContent`, matching tools that declare `outputSchema`.

### Changed

- **Update locked dependencies**
  Refreshed `uv.lock` dependencies (including `pyyaml`, `sqlspec`, `zensical`, `coverage`, and `google-auth`).

---

## v0.20.1 (2026-11-19)

### Bug Fixes

- **Check description lengths across nested and optional tool schema fields** (closes [#116](https://github.com/cofin/litestar-mcp/issues/116))
  `validate_tool_descriptions` and `litestar mcp export-tool-spec --strict-bounds` now check every description below the schema root instead of only those on object properties. Optional and union fields (`anyOf` / `oneOf` / `allOf` branches, such as `Annotated[str, msgspec.Meta(description=...)] | None`), class docstrings on models hoisted into `$defs`, `additionalProperties`, `prefixItems`, `patternProperties`, `dependentSchemas`, `contains`, `propertyNames`, `unevaluatedProperties`, `unevaluatedItems`, `not`, and `if` / `then` / `else` are covered, along with Draft-07 `definitions`, list-valued `items`, nested `$defs`, and RFC 6901 escaped `$ref` names. Violation messages name the nested path (`data.filters.opt_cursor`, `data.labels.*`, `data.pair.[0]`). The root `description` of `inputSchema` and `outputSchema` is not checked. A definition shared by several fields is inspected once and reported under the first path that references it, so validation time stays proportional to schema size for models that reference each other. Projects that run `--strict-bounds` in CI may see new violations for descriptions that were previously skipped.

---

## v0.20.0 (2026-11-12)

### Features

- **Support MCP `2025-11-25` protocol negotiation, `Mcp-Session-Id` lifecycle, `GET /mcp` SSE streams, and resource subscriptions** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#111](https://github.com/cofin/litestar-mcp/issues/111))
  Added `"2025-11-25"` to `SUPPORTED_PROTOCOL_VERSIONS` alongside `"2026-07-28"`, `"2025-06-18"`, and `"2025-03-26"`. `initialize` issues Store-backed `Mcp-Session-Id` headers (`MCPSession`, `MCPSessionStore`, `SESSION_STORE_NAME`, `MCPConfig.session_ttl_seconds`) with strict anonymous-versus-authenticated principal and tenant isolation, `GET /mcp` (`Accept: text/event-stream`, gated by `MCPConfig.enable_get_sse`) streams server-pushed JSON-RPC notifications over `SubscriptionManager.open_session_stream`, `DELETE /mcp` revokes active sessions and queues, and `resources/subscribe` / `resources/unsubscribe` deliver `notifications/resources/updated` with fail-closed `MCPConfig.subscription_authorizer` checks. Extended `MCPStreamableHTTPClient` (`initialize`, `notify`, `open_event_stream`, `subscribe_resource`, `unsubscribe_resource`, `terminate_session`, plus SEP-2575 `Mcp-Param-*` header emission with lazy tool schema caching) and `run_stdio_streamable_http_bridge` for `2025-11-25` sessions.

- **Support SEP-1865 MCP Apps (`io.modelcontextprotocol/ui`) extension, descriptor metadata, and visibility filtering** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#108](https://github.com/cofin/litestar-mcp/issues/108))
  Added `UI_EXTENSION`, `UI_MIME_TYPE`, `MCPConfig.ui_mime_types`, `MCPConfig.filter_app_only_tools`, `MCPRequestContext.ui_capabilities`, and `title`, `icons`, and `meta` (`_meta`) descriptor support across `@mcp_tool`, `@mcp_resource`, `@mcp_prompt`, `MCPOptKeys`, standalone `MCP`, `PromptController` / `@prompt`, `SkillController`, and `Registry`. Automatically advertises `capabilities.extensions["io.modelcontextprotocol/ui"]` in `server/discover` and `initialize` when static or templated `ui://` / `text/html;profile=mcp-app` resources, preloaded UI skills, or visible `_meta.ui` tools are registered; omits `_meta.ui.visibility == ["app"]` tools from `mcp_to_tools(..., include_app_only=False)` by default and from wire `tools/list` when `filter_app_only_tools=True` (`cacheScope: "private"`) while keeping `tools/call` active.

- **Emit automatic `structuredContent` and synthesize cycle-safe `outputSchema` from tool return annotations** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#110](https://github.com/cofin/litestar-mcp/issues/110))
  Added `MCPConfig.auto_output_schema`, `output_schema` overrides (`dict | bool | None`) across `@mcp_tool`, `@tool`, `MCPOptKeys.output_schema`, and standalone `MCP.tool`, plus `type_to_output_schema`, `typed_dict_to_json_schema`, `unwrap_root_object_schema`, `generate_output_schema_for_handler`, `cached_output_schema_for_handler`, and cycle-safe `$defs` recursion handling for recursive `@dataclass`, `attrs`, and `TypedDict` schemas. Tools declaring or inferring an object `outputSchema` automatically return validated JSON objects under `structuredContent` alongside backward-compatible serialized `content[0].text` while honoring application and route `type_encoders`, and `Tool.from_schema` tools validate and dispatch full JSON object schemas over HTTP and MCP `tools/call`.

- **Support RFC 5424 server-to-client structured logging and task progress streaming** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#113](https://github.com/cofin/litestar-mcp/issues/113))
  Added `MCPConfig.logging`, `MCPConfig.default_log_level`, `MCPLogLevel`, `MCP_LOG_LEVELS`, `LOG_LEVEL_SEVERITY`, `validate_log_level`, `log_level_allows`, `logging/setLevel`, `MCPRequestContext.log()`, `MCPStreamableHTTPClient.set_logging_level`, and `MCPTaskStore.update_status_message`. Handlers emit severity-gated `notifications/message` events over strictly session-matched `2025-*` `GET /mcp` SSE streams, stateless `2026-07-28` `subscriptions/listen` (`io.modelcontextprotocol/logLevel`), and in-process `stdio`, while `ToolTaskCall` (`progress_token`, `session_id`, `log_level`) and `TaskRecord` (`status_message` / `statusMessage`) propagate background progress and log streams cleanly across in-process runners and `QueueTaskExecutor` workers.

- **Classify `@mcp_resource(uri=...)` automatically and preserve standalone text/binary MIME types** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#109](https://github.com/cofin/litestar-mcp/issues/109))
  Added `classify_resource_uri` and `uri=` support on `@mcp_resource` so static URIs automatically register under `resources/list` while `{var}` templates register under `resources/templates/list` (rejecting empty, conflicting, or unbalanced-brace URIs at decoration and plugin discovery time). Standalone `@mcp.resource` handlers preserve raw `str` (`text/plain`), `bytes` / `bytearray` (`application/octet-stream`), content blocks (`MCPBlobResource`, `MCPResourceLink`), explicit parameterized MIME types, reserved Python parameter names, and arbitrary multi-segment URI templates without double-JSON-encoding responses or colliding across URI schemes.

- **Add SEP-2640 skill prompts, `list_changed` notifications, request-optional `SkillCatalog`, and `list-skills` CLI** ([#114](https://github.com/cofin/litestar-mcp/pull/114), closes [#112](https://github.com/cofin/litestar-mcp/issues/112))
  Added `MCPSkillsConfig.expose_as_prompts` and `MCPSkillsConfig.list_changed`, `Skill.icons` / `Skill.meta` and `SkillFile.title` / `SkillFile.icons` / `SkillFile.tags` / `SkillFile.meta`, top-level `litestar_mcp.SkillCatalog` export with request-optional `list_skills` / `get_skill` / `read_file` / `notify_list_changed`, `Registry.notify_resources_list_changed` / `Registry.notify_skills_list_changed`, overloaded `get_mcp_request_context(default=...)`, `filter_skills`, `MCPStreamableHTTPClient.list_skills` / `get_skill` / `read_skill_directory`, and the `litestar mcp list-skills` CLI command.

### Bug Fixes

- **Isolate stacked decorator metadata, harden ownership and stream cleanup, and preserve Python 3.14 wrapper annotations** ([#114](https://github.com/cofin/litestar-mcp/pull/114))
  Refactored `MetadataRegistry` to weak target-callable and role isolation so stacked decorators and nested closures sharing a `__qualname__` never leak sibling metadata, shielded LIFO stream cleanups in `StreamCleanupMiddleware`, enforced strict anonymous-versus-principal isolation across `MCPTaskStore` and `SubscriptionManager`, rejected bare POST requests carrying unsupported `MCP-Protocol-Version` headers with `-32022` / HTTP `400`, resolved inherited `Router` and `Controller` tags across prompt filtering and CLI catalog inspection, rejected conflicting post-startup dynamic tool routes, failed closed on `500` when an ASGI response omits `http.response.start`, and restored manually assigned or mutated `__annotations__` on `@wraps`-synthesized handlers under Python 3.14 PEP 649 semantics.

### Documentation

- **Document MCP `2025-11-25` sessions, SEP-1865 MCP Apps, structured outputs, logging, and SEP-2640 skills** ([#114](https://github.com/cofin/litestar-mcp/pull/114))
  Updated all Getting Started, MCP Core, Tasks & Queues, Agents & Bridges, Security & Observability, Architecture SVG diagrams, CLI autodocs, runnable snippets (`mcp_apps_and_structured.py`, `skills_prompts_and_catalog.py`), and `objects.inv` / API reference pages to cover the new protocol capabilities.

---

## v0.19.0 (2026-11-06)

### Features

- **Add first-class optional route `auth` policy metadata across MCP and A2A** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Added optional `auth` fields to `MCPConfig`, `A2AConfig`, and `agent_to_a2a(..., auth=...)` so applications can declare route-level authentication policies alongside `route_opt` without breaking positional `MCPConfig` compatibility.

- **Accept controller instances, `@prompt` callables, shorthand skill URIs, and lazy top-level exports** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Updated `LitestarMCP` to accept pre-instantiated `PromptController` and `SkillController` objects alongside subclasses and `@prompt`-decorated callables in `MCPConfig.prompts`. Updated `SkillCatalog.get` to resolve `"skill://<name>"` shorthand URIs as well as `"skill://<name>/SKILL.md"`. Added lazy package re-exports for `litestar_mcp.agent` and `litestar_mcp.core` symbols, and converted `litestar_mcp.core.serialization` (`encode_json`, `decode_json`, `to_json`, `from_json`) into documented wrapper functions.

- **Extend A2A owner resolution, pre-startup MCP tool bridging, and CLI route filtering** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Updated `_default_owner_resolver` in `litestar_mcp.agent.bridges.a2a` to fall back to `user_name` / `username` user attributes and mapping keys, enabled `mcp_to_tools(app)` to discover routes before `on_startup` lifespan execution, evicted expired locks in `MemorySessionStore`, and propagated `route_filter` / `include_tags` / `exclude_tags` options in `litestar mcp list-tools` and `litestar mcp export-tool-spec`.

### Bug Fixes

- **Preserve content-type parameters on `resources/read` responses** ([#107](https://github.com/cofin/litestar-mcp/pull/107), closes [#106](https://github.com/cofin/litestar-mcp/issues/106))
  Updated `_capture_asgi_response` and `_resource_content_from_response` so `resources/read` preserves full non-charset MIME parameters (such as `;profile=mcp-app`, `; variant=GFM`, and `;profile=mcp-schema`) declared on resource route `media_type` values while stripping transport `charset` parameters.

- **Traverse hoisted `$defs` schemas, encode `Mcp-Name` headers, and propagate queued turn context** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Resolved `#/$defs/<name>` references across `iter_mcp_header_fields` and recursive `validate_tool_descriptions`, RFC 2047 base64-encoded non-ASCII `Mcp-Name` headers in `MCPStreamableHTTPClient`, forwarded `QueuedTurn.dynamic_context` and `PrincipalSnapshot` (`roles`, `scopes`) across `litestar-queues` worker turns, added `Last-Event-ID` SSE replay to `QueuedAgentChatController.stream_turn`, and populated `StepResult.error` on failed in-process `WorkflowEngine` steps.

### Documentation

- **Validate runnable examples, interactive diagrams, and all documentation sections** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Added named `pymdownx.snippets` section slicing across runnable `docs/examples/**/*.py` modules, fixed SVG diagram bounding boxes and accessibility labels, aligned all guides and API reference pages (retiring legacy migration pages with static HTML redirects in `tools/docs/postbuild.py`), and configured `zensical.toml` `exclude_docs` as a multiline gitignore string.

### Changed

- **Update locked dependencies and pre-commit hooks** ([#107](https://github.com/cofin/litestar-mcp/pull/107))
  Updated `uv.lock` dependencies (including `google-genai`, `litestar-queues`, `sqlspec`, `ruff`, and `zensical`) and updated `ruff-pre-commit` to `v0.17.4` in `.pre-commit-config.yaml`.

---

## v0.18.0 (2026-11-03)

### Features

- **Support distributed MCP Tasks on `litestar-queues` via `QueueTaskExecutor`** ([#104](https://github.com/cofin/litestar-mcp/pull/104))
  Added `QueueTaskExecutor` so long-running MCP Tasks run on workers managed by `litestar-queues` (optional `queues` extra). Set it on `MCPTaskConfig(executor=...)` and register `QueuePlugin` on the same app; `LitestarMCP` attaches the executor's task dependencies to the queue during app init. `MCPTaskConfig.executor` is typed by the `MCPTaskExecutor` protocol, so the core package never imports `litestar-queues`. Supports fail-closed principal loading (`principal_loader`), cooperative cancellation, cross-replica resumption on `input_required`, and internal job dispatch decoupling. `MCPTaskStore.update` returns merged responses and `MCPTaskStore.create` takes a keyword-only `local`. The `queues` extra now requires `litestar-queues>=0.13.0`, whose standalone workers run the application lifespan, so MCP Tasks and durable workflows execute on every worker placement.

- **Support durable workflow execution on `litestar-queues` via `DurableWorkflowEngine`** ([#104](https://github.com/cofin/litestar-mcp/pull/104))
  Added `DurableWorkflowEngine`, `WorkflowStore`, `WorkflowRun`, and `NodeRecord` in `litestar_mcp.queues` for durable, distributed DAG workflows. `DurableWorkflowEngine(workflows)` is a Litestar plugin: registered next to `QueuePlugin` it attaches its task dependencies, stores records in the app's `stores` registry (`litestar_mcp_workflows`), and provides itself as the `workflow_engine` dependency. Provides idempotent node scheduling with reservation cleanup, at-least-once node execution, per-run watchdog ticks that recover lost advances, configurable run timeouts, and rejects immediate execution backends when the watchdog is active.

- **Infer configuration that previously had to be spelled out** ([#104](https://github.com/cofin/litestar-mcp/pull/104))
  - `mcp_tool`, `mcp_resource`, and `mcp_prompt` decorators default `name` to the function name, and the route opt keys accept `True` (`@get("/users", mcp_tool=True)`) to do the same.
  - Resources advertise the route's `media_type` as their MIME type when no `mcp_resource_mime_type` / `mime_type` override is set.
  - `MCPTaskConfig.store` defaults to the app's `stores` registry entry `litestar_mcp_tasks`, so a shared `StoreRegistry` covers MCP Tasks.
  - `AgentRuntime` is a Litestar plugin that provides itself as the `runtime` dependency used by `AgentChatController`.
  - `LitestarA2A` accepts an `AgentExecutor` in place of a `RequestHandler` and wraps it in `DefaultRequestHandler` with an `InMemoryTaskStore`.

### Documentation

- **Overhaul documentation, interactive architecture diagrams, and PEP 257 field docstrings** ([#105](https://github.com/cofin/litestar-mcp/pull/105))
  Migrated the documentation site to Zensical with a 7-tab architecture, interactive SVG architecture diagrams, PEP 257 field docstrings across all public structs, dataclasses, and classes, automated CLI reference generation, and Sphinx v2 `objects.inv` / `llms.txt` post-build verification.

---

## v0.17.0 (2026-11-02)

### Features

- **Support MCP `ToolAnnotations` via route opt keys and HTTP method inference** ([#103](https://github.com/cofin/litestar-mcp/pull/103), closes [#99](https://github.com/cofin/litestar-mcp/issues/99))
  Added `ToolAnnotations`, `MCPOptKeys.annotations` (`mcp_annotations`), `MCPOptKeys.read_only` (`mcp_read_only`), and `MCPConfig.infer_http_method_annotations` so Litestar routes and `@tool` callables serialize `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`, and `title` under `tools/list` `annotations`.

- **Support dual-version stateless Streamable HTTP negotiation** ([#103](https://github.com/cofin/litestar-mcp/pull/103), closes [#100](https://github.com/cofin/litestar-mcp/issues/100))
  Added `SUPPORTED_PROTOCOL_VERSIONS` (`2026-07-28`, `2025-06-18`, `2025-03-26`) so `/mcp` negotiates both `2026-07-28` (`server/discover` with SEP-2575 request header validation) and `2025-06-18` / `2025-03-26` (`initialize`, `notifications/initialized`, `ping`, `202 Accepted` notifications, and `204 No Content` on `DELETE /mcp`) on a single stateless endpoint.

- **Honor route handler description, strip docstring DI sections, and add `export-tool-spec` CLI** ([#103](https://github.com/cofin/litestar-mcp/pull/103), closes [#101](https://github.com/cofin/litestar-mcp/issues/101))
  Updated `extract_description_sources` and `strip_docstring_sections` to honor `handler.description` / `handler.summary` and strip Google, Sphinx, and NumPy parameter/return/raises docstring sections from top-level tool, resource, and prompt descriptions while preserving per-parameter descriptions in `inputSchema.properties`. Added `litestar mcp export-tool-spec` to export static `{"tools": [...]}` manifests without booting the ASGI server.

- **Support `LitestarA2A` route opt discovery, tenant resolution, and `HTTP+JSON` transport** ([#103](https://github.com/cofin/litestar-mcp/pull/103), closes [#102](https://github.com/cofin/litestar-mcp/issues/102))
  Added `A2AConfig.agent_card_route_opt`, `A2AConfig.tenant_header`, and `A2AConfig.enable_http_json` so `LitestarA2A` discovers `AgentCard` metadata from route `opt` dictionaries, propagates tenant context from `X-A2A-Tenant` headers and `/{tenant}/...` routes into `ServerCallContext.state["tenant"]`, and serves the A2A v1.0 `HTTP+JSON` REST binding alongside JSON-RPC 2.0.

---

## v0.16.0 (2026-10-18)

### Breaking Changes

- **Make `SkillCatalog` accessors asynchronous and request-aware**
  `SkillCatalog.skills`, `list_page`, `get_by_uri`, `read_file`, and `read_directory` are now `async` methods accepting an optional `Request` so dynamic `SkillSource` backends can resolve skills per caller. Direct callers inspecting a static filesystem snapshot can read `FilesystemSkillSource(paths).skills`.

### Features

- **Add request-aware `SkillSource` protocol and dynamic skill composition**
  Added the `SkillSource` protocol, `FilesystemSkillSource`, in-memory `Skill.build` / `Skill.from_content` and `SkillFile.from_content` constructors, and `MCPSkillsConfig.sources` so applications can serve caller-scoped, database-backed, or lazily loaded Agent Skills over MCP alongside static filesystem folders while preserving SHA-256 manifest integrity verification.

- **Support universal dependency injection and nested router discovery for tools and controllers**
  `@tool`, `SkillController`, and `PromptController` now resolve Litestar `Provide` / `Dependency` providers, Dishka `FromDishka[T]` dependencies, third-party `Annotated[T, Inject()]` / `Depends(fn)` markers, and custom `ToolContext(container=..., dependency_resolver=...)` hooks across HTTP endpoints, MCP `tools/call` / `prompts/get`, and standalone `AgentRuntime` turns. `LitestarMCP` also recursively discovers and deduplicates `SkillController` and `PromptController` classes mounted inside nested `Router` and `DishkaRouter` trees.

---

## v0.15.0 (2026-10-04)

### Features

- **Agent abstractions, class-based controllers, and Google GenAI runtime**
  Added high-level agent primitives integrating directly with Litestar:
  - Class-based `PromptController` and `SkillController` compile each method into an internal route handler preserving Litestar guards and dependency injection providers. Class instructions are automatically prepended to the first user message, adhering to MCP's user/assistant role constraint.
  - Core `Tool` and `@tool` abstraction with type-based context injection (`ToolContext`, `ASGIConnection`, `Request`) and strict `msgspec` argument validation.
  - Hierarchical `Agent` and `AgentGroup` models with non-mutating coordinator boundaries and `Literal`-typed `transfer_to_agent` tools.
  - `GoogleGenAIClient` defaulting to `gemini-3.8-flash` with automatic thought signature and provider call ID preservation, structured function response envelopes, thinking token tracking, and shared `httpx2` client support.
  - Pluggable `SessionStore` implementations (`MemorySessionStore` and `LitestarStoreSessionStore`) with per-session locks, TTL eviction, and strict owner scoping.
  - Realtime SSE chat streaming via `AgentChatController` with typed `AgentStreamFrame` structures, keepalive pings, and `Last-Event-ID` cursor recovery.
  - Concurrent in-process DAG execution engine via `DynamicWorkflow` and `WorkflowEngine` with ready queue scheduling and upstream output passing.
  - Protocol bridges for bidirectional MCP (`agent_to_mcp`, `mcp_to_tools`, `discover_mcp_tools`) and A2A 1.0 (`agent_to_a2a`).
  - OpenTelemetry observability using vendor-neutral GenAI semantic conventions (`invoke_agent`, `execute_tool`) with `enable_spans=False` default matching `sqlspec`.

---

## v0.14.0 (2026-09-14)

### Breaking Changes

- **Move the HTTP client to `httpx2` and drop the `bridge` extra**
  The runtime dependency on `httpx` is replaced by `httpx2`. The stdio bridge reads server-sent events with `httpx2`'s built-in `EventSource`, so the `bridge` extra and `httpx-sse` are gone, and `max_message_size` now bounds each incoming event as well as each stdin message.

- **Require modern MCP requests and canonical APIs**
  `MCP.run()` now defaults to `transport="streamable-http"` and rejects the removed `"sse"` selector. Use `MCPRequestContext` and `MCPTaskStore` instead of the removed MCP `RequestContext` and `InMemoryTaskStore` aliases. Missing, null, boolean, container, and fractional request IDs are rejected before tool dependency resolution, execution, or stream allocation. Current task, subscription, cache, and application-session settings remain available.

- **Remove the built-in OIDC auth backend and protected-resource manifest**
  Removed `litestar_mcp.auth`, `litestar_mcp.manifests`, `MCPConfig.auth`, `MCPConfig.register_oauth_protected_resource`, and `/.well-known/oauth-protected-resource`. Authentication is the app's Litestar middleware (`litestar-security` or a custom `AbstractAuthenticationMiddleware`); declare an opt-based policy with `MCPConfig.route_opt` and publish RFC 9728 metadata from the security plugin. The runtime dependency is `litestar` instead of `litestar[jwt]`.

- **Bound subscription queues**
  `MCPConfig.stream_queue_capacity` (default `256`) bounds each `subscriptions/listen` queue. A subscriber that falls behind receives the `resultType: "complete"` response for its subscription and is then closed instead of growing memory without limit.

- **Group the package into `core`, `mcp`, `a2a`, and `utils`**
  `litestar_mcp.core` holds the protocol-agnostic primitives (JSON-RPC, subscription streams, schema building, serialization, typing, exceptions); `litestar_mcp.mcp` holds the MCP plugin, configuration, routes, executor, registry, tasks, bridge, and CLI; `litestar_mcp.a2a` holds the optional A2A adapter; `litestar_mcp.utils` keeps the decorators and signature helpers. Root imports are unchanged and `litestar_mcp.A2AConfig` / `litestar_mcp.LitestarA2A` resolve lazily without importing `a2a-sdk` at package import time. Deep module paths moved without compatibility aliases.

### Features

- **Serve Agent Skills over MCP**
  Added `MCPSkillsConfig` and the opt-in `io.modelcontextprotocol/skills` extension, which loads a static catalog of `<path>/<name>/SKILL.md` folders once at startup. `skills/list` and `skills/get` return each skill's frontmatter and a SHA-256 manifest of its files, and `resources/directory/read` lists the entries directly under a skill directory when `directory_read` is enabled. Skill files themselves are served through the existing `resources/read` method under `skill://<name>/<relative-path>` URIs, alongside handler-declared resources.

- **Add Litestar-native in-process stdio serving**
  Added `litestar mcp stdio`, `run_stdio_async`, and a streaming ASGI transport. Standalone stdio now runs through the application's real MCP route, lifespan, middleware, guards, and dependency system; the HTTP bridge remains available for already-running servers.

- **Add standards-backed optional A2A support**
  Added `litestar-mcp[a2a]` and the narrow `litestar_mcp.a2a.A2AConfig` / `LitestarA2A` adapter around the official A2A 1.0 SDK. Litestar owns HTTP, JSON, SSE, guards, middleware, and disconnect cleanup; the optional extra uses bare `a2a-sdk`. The RPC route is exempt from CSRF, hidden from OpenAPI unless `A2AConfig.include_in_schema` is set, validates the request's `A2A-Version` header regardless of the configured context builder, reports `scope["user"]` objects that carry `is_authenticated` as such, and serves the agent card with `ETag` and `Cache-Control`. Only A2A 1.0 is accepted: requests must send `A2A-Version: 1.0` (or a `1.0.x` patch version) and use the 1.0 method names and protobuf JSON shapes. `A2AConfig.context_builder` receives `(request, context)` and may be synchronous or asynchronous. Notifications are answered with HTTP 204 without running the handler, while explicit null IDs still get a response. The card's JSONRPC interface URL may carry a proxy or `root_path` prefix ahead of `A2AConfig.path`. An authenticated principal without an `id`, `sub`, or `username` is refused unless a context builder supplies the SDK user, so it never shares the anonymous task owner. Requires `a2a-sdk` 1.1.4 or later.

- **Stream progress on the requesting response**
  A request carrying `_meta.progressToken` is answered on its own `text/event-stream` response: `MCPRequestContext.report_progress` emits `notifications/progress` there, followed by the JSON-RPC response. Progress is never fanned out to `subscriptions/listen` streams.

### Bug Fixes

- **Fix nested tool schemas and harden subscriptions**
  Tool input schemas now hoist the `$defs` of `msgspec` Structs and nested Pydantic models to the schema root so their `$ref` entries resolve, and `attrs` classes are described by their fields. Tool schemas are built once per handler instead of on every request. The cross-worker subscription listener skips undecodable events and resubscribes after a backend error instead of stopping silently, and streams closed at shutdown receive their terminal response. `schema_dump` caches encoder maps by content and returns JSON-safe values for Pydantic models. Unexpected JSON-RPC handler errors no longer send the exception message to the client.

- **Close streamed work and use native stdio lifespan**
  Request progress and A2A responses use bounded channels with backpressure and producer-owned iterator cleanup. Configurable cleanup deadlines report incomplete cancellation. Stdio enters native `Litestar.lifespan()`; the public manual `app_lifespan` helper is removed. Its shutdown timeout applies after successful startup; application hooks own bounded, shielded startup unwind.

---

## v0.13.2

### Bug Fixes

- **Resolve tool wire names from `Parameter(name=...)`** ([#93](https://github.com/cofin/litestar-mcp/pull/93), closes [#92](https://github.com/cofin/litestar-mcp/issues/92))
  A parameter whose wire alias came from `QueryParameter(name=...)` or `ParameterKwarg(name=...)` was advertised and dispatched under its Python name, so Litestar never read it and the handler ran as if the argument had never been sent. This made every `advanced-alchemy` filter provider silently inert over MCP. Wire names now resolve from `.name`, and header/cookie parameters are excluded from query wire-name resolution. Advertised names change for affected parameters (for example `category_name_in` becomes `categoryNameIn`). For compatibility, the Python name is still accepted at dispatch and rewritten to the wire name, logging a warning; the wire name wins when both are sent.

### Miscellaneous

- **Correct the contributor clone URL** ([#91](https://github.com/cofin/litestar-mcp/pull/91))
  The README development instructions now clone the canonical `cofin/litestar-mcp` repository.

---

## v0.13.1 (2026-08-24)

### Bug Fixes

- **Preserve native dispatch for controllers and request bodies** ([#94](https://github.com/cofin/litestar-mcp/pull/94))
  MCP tools declared on controllers now resolve path parameters without requiring route handlers to support weak references. Path metadata is cached per application so separate Litestar applications remain isolated. Omitted request bodies now use the handler's declared default, while explicit falsey JSON bodies such as `null`, `false`, `0`, empty strings, empty lists, and empty objects are passed through unchanged.

---

## v0.13.0 (2026-08-19)

### Features

- **Configure MCP router options and discovery route ownership** ([#88](https://github.com/cofin/litestar-mcp/pull/88))
  Added `MCPConfig.route_opt` for mounted-router policies and separate controls for registering the OAuth protected-resource metadata and agent-card discovery routes. Applications can now let another plugin own the RFC 9728 root path without a duplicate-route startup failure.

---

## v0.12.0 (2026-07-29)

### Breaking Changes

- **Stateless MCP 2026-07-28**
  MCP is now POST-only and request-scoped. The initialize handshake, sessions, ping, GET/DELETE transport handlers, replay, and the experimental MCP server manifest were removed. Every request carries protocol, client, method, name, and custom-header metadata; use `server/discover` for capabilities.

### Features

- **Tasks, subscriptions, and MRTR**
  Added filtered `subscriptions/listen` streams, the opt-in `io.modelcontextprotocol/tasks` extension, durable Litestar Store task records, and typed multi-round-trip `input_required` results for tools, resources, and prompts.

- **Concurrent stdio bridge**
  The bridge now forwards independent request-scoped POST streams concurrently, multiplexes subscription responses, maps cancellation to stream closure, and lazily maps annotated tool parameters to MCP headers.

---

## v0.11.1

### Bug Fixes

- **Hide MCP plugin discovery routes from OpenAPI by default**
  `MCPConfig.include_in_schema=False` now hides the plugin-owned `/.well-known/oauth-protected-resource`, `/.well-known/agent-card.json`, and `/.well-known/mcp-server.json` routes from generated OpenAPI schemas, matching the existing default behavior for the `/mcp` transport route. Marked application routes remain visible in OpenAPI unless the application hides them separately, and `include_in_schema=True` opts all MCP plugin routes back in.

---

## v0.11.0

### Features

- **Support binary resources and explicit tool content blocks**
  Adds `MCPResourceLink`, `MCPBlobResource`, and `MCPToolResult` helpers for protocol-shaped tool results. Marked resources can now advertise MIME metadata with `mcp_resource_mime_type` or `mcp_resource(..., mime_type=...)` and `resources/read` returns binary handler responses as base64 `blob` contents. Embedded blobs are capped by `MCPConfig.max_blob_bytes` before encoding; set it to `None` to rely on deployment or client limits instead.

---

## v0.10.0

### Features

- **Add a Litestar CLI stdio bridge for Streamable HTTP** ([#79](https://github.com/cofin/litestar-mcp/pull/79))
  Adds `litestar --app my_app:app mcp bridge` and the `litestar-mcp[bridge]` extra for stdio-only MCP clients that need to reach a running Litestar MCP app. The command is registered by the `LitestarMCP` CLI plugin, defaults to the loaded app's `MCPConfig.base_path`, and supports base URL overrides, explicit endpoints, discovery from `/.well-known/mcp-server.json`, static headers, token providers, stream errors, and session cleanup. It shields stdio output from accidental application `print` calls, reports unreachable endpoints with a bridge-owned error message, and caps each stdin JSON-RPC message at 16 MiB by default, configurable with `--max-message-size`. The bridge is implemented directly on `httpx` and optional `httpx-sse` and does not depend on the official `mcp` Python SDK or its server-side transport dependencies.

- **Support authenticated stdio principals** ([#76](https://github.com/cofin/litestar-mcp/pull/76), closes [#74](https://github.com/cofin/litestar-mcp/issues/74))
  Adds public `MCPStdioContext` support for `MCP.run(transport="stdio", stdio_context=...)`. Standalone stdio dispatch now seeds synthetic Litestar scopes with `user`, `auth`, copied `session`, copied `state`, and a resolved `owner_id` so tools, resources, prompts, guards, and task execution can run on behalf of a process-local principal.

- **Allow custom auth headers and token prefixes** ([#77](https://github.com/cofin/litestar-mcp/pull/77), closes [#75](https://github.com/cofin/litestar-mcp/issues/75))
  `MCPAuthBackend` now accepts `header_name` and `token_prefix` options. Existing `Authorization: Bearer` deployments keep the default behavior, while identity proxy deployments such as Google Cloud IAP and AWS ALB OIDC can validate raw or custom-prefixed JWTs from their provider-specific headers.

### Bug Fixes

- **Honor custom base paths in standalone internal routes** ([#79](https://github.com/cofin/litestar-mcp/pull/79))
  Standalone `MCP.tool()`, `MCP.resource()`, and `MCP.prompt()` internal dispatch routes now follow `MCPConfig.base_path` instead of hard-coding `/mcp/internal/...`.

- **Return the correct SSE content type for GET streams** ([#79](https://github.com/cofin/litestar-mcp/pull/79))
  `GET /mcp` now advertises `text/event-stream` so strict SSE clients accept the Streamable HTTP event stream.

- **Reduce routine lifecycle log noise** ([#76](https://github.com/cofin/litestar-mcp/pull/76), closes [#73](https://github.com/cofin/litestar-mcp/issues/73))
  Routine startup, registry callback, and router-invalidation lifecycle messages are now logged at debug level instead of warning level.

### Miscellaneous

- **Align reference and security documentation** ([#78](https://github.com/cofin/litestar-mcp/pull/78), [#79](https://github.com/cofin/litestar-mcp/pull/79))
  Adds reference coverage for `MCP`, `MCPStdioContext`, auth helpers, tool-call callback protocols, and the bridge API. Also adds security guidance for domain authorization, bridge identity boundaries, and safe file/path arguments.

---

## v0.9.0 (2026-06-29)

### Breaking Changes

- **Tighten standalone transport internals** ([#70](https://github.com/cofin/litestar-mcp/pull/70))
  Internal transport callers now pass a `RequestContext` to `JSONRPCRouter.dispatch()`. `litestar_mcp.routes.build_jsonrpc_router` is no longer exported, and handler-signature helpers moved to `litestar_mcp.utils.handler_signature`. Applications should prefer the public `MCP` and `LitestarMCP` entry points instead of private router construction.

### Features

- **Add a standalone MCP application surface** ([#70](https://github.com/cofin/litestar-mcp/pull/70), closes [#71](https://github.com/cofin/litestar-mcp/issues/71), [#72](https://github.com/cofin/litestar-mcp/issues/72))
  Adds `MCP(...)` for applications whose primary surface is an MCP server. Standalone apps can register `@mcp.tool`, `@mcp.resource`, and `@mcp.prompt` callables, lazily expose `mcp.app`, pass normal Litestar app and route-handler options, run SSE through the Litestar CLI, and run line-delimited stdio JSON-RPC while manually driving ASGI lifespan.

### Miscellaneous

- **Clean up runtime, docs, and optional dependency internals** ([#70](https://github.com/cofin/litestar-mcp/pull/70))
  Refreshes examples, snippet coverage, optional Dishka dependency-key handling, router caching/session plumbing, framework-native serialization paths, release tooling, and Python 3.14 CI coverage.

---

## v0.8.0 (2026-06-24)

### Features

- **Add tool-call observability callbacks** ([#69](https://github.com/cofin/litestar-mcp/pull/69), closes [#68](https://github.com/cofin/litestar-mcp/issues/68))
  Adds `MCPConfig.before_tool_call` and `MCPConfig.after_tool_call` hooks around `tools/call` dispatch for audit, metrics, and tracing use cases. The after hook receives either the result or exception plus elapsed dispatch duration, and hook failures are logged without changing tool-call behavior.

### Bug Fixes

- **Exclude Dishka-resolved provider params from tool inputs** ([#69](https://github.com/cofin/litestar-mcp/pull/69), closes [#67](https://github.com/cofin/litestar-mcp/issues/67))
  Litestar `Provide(...)` factory parameters whose annotated type can be resolved from `app.state.dishka_container` are no longer emitted as MCP tool arguments. Ordinary provider-declared inputs, such as pagination and filter values, still appear in schemas and dispatch.

---

## v0.7.2 (2026-06-11)

### Bug Fixes

- **Include provider-declared query parameters in MCP schemas** ([#65](https://github.com/cofin/litestar-mcp/pull/65), closes [#64](https://github.com/cofin/litestar-mcp/issues/64))
  Query parameters declared on Litestar dependency providers now appear in MCP tool input schemas and are forwarded during tool execution, so provider-backed pagination and aliases are discoverable and callable by MCP clients.

---

## v0.7.1 (2026-06-09)

### Bug Fixes

- **Fix published project URLs** ([#60](https://github.com/cofin/litestar-mcp/pull/60))
  Corrects package metadata links so the project URL points at the GitHub repository and the documentation URL points at the published docs site.

- **Return 202 for accepted Streamable HTTP notifications** (closes [#61](https://github.com/cofin/litestar-mcp/issues/61))
  Accepted JSON-RPC notifications over MCP Streamable HTTP now return `202 Accepted` with an empty body, matching the MCP transport requirement for accepted JSON-RPC notifications and responses sent via POST.

- **Apply filters to direct tool and resource invocation** (closes [#62](https://github.com/cofin/litestar-mcp/issues/62))
  `include_*` and `exclude_*` filters now gate direct `tools/call` and `resources/read` invocation in addition to list responses. A filtered tool, resource, or resource template is treated like an unknown name or URI. Filters narrow the MCP exposure surface; Litestar guards and auth middleware remain the access-control boundary.

---

## v0.7.0 (2026-06-07)

### Features

- **Paginate MCP list methods** ([#58](https://github.com/cofin/litestar-mcp/pull/58), closes [#47](https://github.com/cofin/litestar-mcp/issues/47))
  Adds opaque cursor pagination for MCP list methods so clients can page through tools, resources, resource templates, and prompts using `nextCursor`.

### Bug Fixes

- **Converge handler signature introspection** ([#58](https://github.com/cofin/litestar-mcp/pull/58), closes [#49](https://github.com/cofin/litestar-mcp/issues/49))
  Uses the same handler-signature introspection path for schema generation and execution-time argument handling, reducing drift between advertised input schemas and accepted call arguments.

- **Document the MCP primitive error contract** ([#58](https://github.com/cofin/litestar-mcp/pull/58), closes [#48](https://github.com/cofin/litestar-mcp/issues/48))
  Locks and documents the primitive-level error contract for tools, resources, and prompts. Handler HTTP status is preserved in error data where relevant instead of minting non-standard JSON-RPC codes.

### Miscellaneous

- **Document MCP Prompts end-to-end** ([#58](https://github.com/cofin/litestar-mcp/pull/58), closes [#56](https://github.com/cofin/litestar-mcp/issues/56))
  Adds Prompts coverage across the usage guide, API reference, README, and task-manager example.

---

## v0.6.0 (2026-06-04)

### Features

- **Add MCP Prompts support** ([#46](https://github.com/cofin/litestar-mcp/pull/46))
  Adds MCP Prompts support, including prompt discovery and retrieval via `prompts/list` and `prompts/get`.

### Bug Fixes

- **Unwrap `Annotated` parameters in input schemas** ([#53](https://github.com/cofin/litestar-mcp/pull/53), closes [#52](https://github.com/cofin/litestar-mcp/issues/52))
  Unwraps `Annotated[T, Parameter(...)]` declarations when generating MCP tool input schemas so Litestar parameter metadata does not hide the underlying value type.

### Miscellaneous

- **Update for Litestar 3 deprecations** ([#54](https://github.com/cofin/litestar-mcp/pull/54))
  Updates runtime, docs, and tests for Litestar 3 deprecation paths.

---

## v0.5.1 (2026-04-19)

### Bug Fixes

- **Restore full Litestar execution parity** ([#44](https://github.com/cofin/litestar-mcp/pull/44), closes [#41](https://github.com/cofin/litestar-mcp/issues/41), [#42](https://github.com/cofin/litestar-mcp/issues/42), [#43](https://github.com/cofin/litestar-mcp/issues/43))
  Runs MCP tool execution through the full Litestar request lifecycle for hooks, renamed fields, and path-parameter coercion.

---

## v0.5.0 (2026-04-19)

### Breaking Changes

- **Remove scope enforcement and `auth` extra** ([#40](https://github.com/cofin/litestar-mcp/pull/40))
  Removes inline scope enforcement so scopes are discovery metadata and Litestar guards are the access-control surface. The legacy `auth` extra was removed and auth dependencies now install with the core package.

### Features

- **Add consumer-readiness features** ([#40](https://github.com/cofin/litestar-mcp/pull/40))
  Adds structured tool/resource descriptions, resource templates, `resources/templates/list`, `completion/complete`, injectable JWKS cache support, and well-known discovery documents.

### Miscellaneous

- **Refresh docs and examples for consumer usage** ([#40](https://github.com/cofin/litestar-mcp/pull/40))
  Raises the supported Python floor to 3.10, renames bundled examples to `hello_world` and `task_manager`, adds example tests and snippet markers, and updates docs to prefer Litestar route kwargs such as `mcp_tool="name"`.

---

## v0.4.0 (2026-04-16)

### Features

- **Switch to Streamable HTTP** ([#32](https://github.com/cofin/litestar-mcp/pull/32))
  Replaces the legacy REST endpoint surface with MCP Streamable HTTP, using `GET /mcp` for SSE and `POST /mcp` for JSON-RPC requests.

### Miscellaneous

- **Add database integration test matrix** ([#34](https://github.com/cofin/litestar-mcp/pull/34))
  Adds database-backed integration coverage for Advanced Alchemy, SQLSpec, Dishka, and auth-mode combinations.

---

## v0.3.0 (2026-03-22)

### Features

- **Align with MCP JSON-RPC, transport, and auth specs** ([#13](https://github.com/cofin/litestar-mcp/pull/13))
  Adds MCP spec compliance for JSON-RPC 2.0, Streamable HTTP, and OAuth auth bridging.

---

## v0.2.2 (2025-09-30)

### Bug Fixes

- **Remove duplicate CLI `pass_context` decorator** ([#6](https://github.com/cofin/litestar-mcp/pull/6))
  Removes a duplicate `pass_context` decorator from CLI commands.

---

## v0.2.1 (2025-09-28)

### Features

- **Add Litestar CLI plugin integration** ([#5](https://github.com/cofin/litestar-mcp/pull/5))
  Implements Litestar CLI plugin integration.

---

## v0.2.0 (2025-09-27)

### Features

- **Add CLI interface** ([#4](https://github.com/cofin/litestar-mcp/pull/4))
  Adds the initial command-line interface.

---

## v0.1.0 (2025-09-06)

### Features

- **Initial release**
  Adds the initial Litestar MCP plugin with route marking via `mcp_tool` and `mcp_resource` kwargs, automatic route discovery, REST-based MCP endpoints, OpenAPI schema exposure, `MCPConfig`, and support for tools and resources.

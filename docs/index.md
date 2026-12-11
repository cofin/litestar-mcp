---
title: Litestar MCP
hide:
  - navigation
---

<div class="lm-hero lm-home-hero">
  <img class="lm-hero-banner lm-hero-banner--light" src="assets/banner-inline-light.svg" alt="Litestar MCP">
  <img class="lm-hero-banner lm-hero-banner--dark" src="assets/banner-inline-dark.svg" alt="Litestar MCP">
  <p class="lm-hero-lead">
    Expose Litestar routes as MCP tools, resources, prompts, and skills—and run guarded agents, background tasks, durable workflows, and A2A endpoints on the same ASGI app.
  </p>
  <div class="lm-hero-actions">
    <a class="lm-cta lm-cta--primary" href="getting-started/">Getting Started</a>
    <a class="lm-cta" href="architecture/">System Architecture</a>
    <a class="lm-cta" href="reference/">API Reference</a>
  </div>
</div>

## Quick Look

Pick the style that fits your app. All three run on the same Litestar ASGI stack.

=== "Litestar Plugin"

    Add `LitestarMCP` to an existing Litestar app and mark the routes you want to expose:

    ```python title="litestar_app.py"
    --8<-- "docs/examples/snippets/framework_litestar.py:example"
    ```

=== "Standalone MCP App"

    Use the standalone `MCP` wrapper when building a dedicated server with tool, resource, and prompt decorators:

    ```python title="standalone_app.py"
    --8<-- "docs/examples/snippets/standalone_minimal.py:example"
    ```

=== "Agent Runtime"

    Pair an agent and runtime with a model client to serve chat and tool-calling turns over HTTP:

    ```python title="agent_app.py"
    from litestar import Litestar
    from litestar_mcp import tool
    from litestar_mcp.agent import Agent, AgentChatController, AgentRuntime, GoogleGenAIClient


    @tool
    def lookup_order(order_id: str) -> dict[str, str]:
        """Look up order shipment status by ID."""
        return {"order_id": order_id, "status": "in_transit"}


    support = Agent(
        name="support",
        description="Answers customer order questions.",
        instructions="Check order status before replying.",
        tools=[lookup_order],
    )
    runtime = AgentRuntime(support, default_model=GoogleGenAIClient())
    app = Litestar(route_handlers=[AgentChatController], plugins=[runtime])
    ```

## Capabilities

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3>Route Exposure</h3>
      <p>Mark existing Litestar routes as tools, resources, or prompts without rewriting handlers. Every call runs through your existing middleware, guards, validation, and dependency injection.</p>
    </div>
    <a href="learn/marking-routes/">Route Marking &amp; Decorators &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Transports and Clients</h3>
      <p>Serve modern stateless and session-aware MCP traffic on one endpoint, run local stdio servers for desktop hosts, or connect to upstream MCP servers with an async client.</p>
    </div>
    <a href="learn/discovery/">Transport &amp; Discovery &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Skills, UI, and Gateways</h3>
      <p>Publish reusable Agent Skills, render interactive UI views, add argument completions and user prompts, or layer transforms and OpenAPI imports into one gateway.</p>
    </div>
    <a href="learn/composition-and-transforms/">Composition &amp; Transforms &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Tasks and Workflows</h3>
      <p>Run long-running tool calls and multi-step workflows in process or across worker replicas. Caller identity, progress updates, and cancellation carry through to every worker.</p>
    </div>
    <a href="queues/">Tasks, Queues &amp; Workflows &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Agent Runtime</h3>
      <p>Coordinate single agents or specialist handoff groups with clear turn, tool, and timeout budgets. Stream responses over SSE with owner-scoped session history.</p>
    </div>
    <a href="agents/">Agents &amp; Protocols &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Security and Protocols</h3>
      <p>Protect endpoints with OAuth 2.1, bearer tokens, or Litestar guards, and expose agents over Agent2Agent and Agent Client Protocol endpoints.</p>
    </div>
    <a href="security/oauth/">OAuth &amp; Security &rarr;</a>
  </div>
</div>

## Request Flow

Every MCP request enters the mounted endpoint and dispatches in memory through Litestar's router. Authentication, guards, dependency injection, and tracing run once for both HTTP and MCP traffic.

--8<-- "tools/docs/includes/diagram-request-pipeline.html"

## Installation

Install the core package or add optional extras for a2a, acp, google-genai, oauth, opentelemetry, queues, or all integrations:

=== "uv"

    ```bash
    uv add litestar-mcp
    uv add "litestar-mcp[all]"
    ```

=== "pip"

    ```bash
    pip install litestar-mcp
    pip install "litestar-mcp[all]"
    ```

=== "pdm"

    ```bash
    pdm add litestar-mcp
    pdm add "litestar-mcp[all]"
    ```

=== "poetry"

    ```bash
    poetry add litestar-mcp
    poetry add "litestar-mcp[all]"
    ```


## Documentation

| Domain | What You Will Find |
| :--- | :--- |
| [**Getting Started**](getting-started/index.md) | Installation, five-minute quickstart, standalone servers, [local dev and testing](getting-started/dev-and-testing.md), and core concepts. |
| [**Architecture & Examples**](architecture/index.md) | Interactive system diagrams, the ten-variant Notes reference matrix, and single-file `uv` examples. |
| [**MCP Core**](learn/index.md) | Tools, resources, prompts, skills, interactive UI, [composition and transforms](learn/composition-and-transforms.md), transports, and clients. |
| [**Tasks, Queues & Workflows**](queues/index.md) | Background MCP tasks, distributed queue workers, durable multi-step workflows, and queued agent turns. |
| [**Agents & Protocols**](agents/index.md) | Guarded agent runtime, specialist handoffs, streaming sessions, protocol bridges, A2A, and ACP. |
| [**Security & Operations**](security/index.md) | OAuth 2.1, authentication middleware, route scopes, OpenTelemetry tracing, and [multi-replica deployment](security/deployment.md). |
| [**Reference**](reference/index.md) | Curated API docs for every module, generated CLI reference, contributor workflow, and changelog. |

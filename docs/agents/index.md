---
title: Agents & Protocols
---

# Agents and Protocols

Use `litestar-mcp` to build tool-calling agents, coordinator-specialist groups, and streaming chat endpoints inside your Litestar app. You can expose those same agents over MCP, A2A 1.0, and ACP without duplicating handlers or schemas.

```python title="agent_quickstart.py"
from litestar import Litestar
from litestar_mcp import tool
from litestar_mcp.agent import Agent, AgentChatController, AgentRuntime, GoogleGenAIClient


@tool
def lookup_order(order_id: str) -> dict[str, str]:
    """Return shipment status for an order."""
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

--8<-- "tools/docs/includes/diagram-agent-runtime-and-bridges.html"


## Installation and Model Providers

The base `litestar-mcp` package includes the agent runtime, session stores, chat controller, MCP bridges, ACP server and stdio transport, and eight built-in HTTP model providers. Those built-in providers cover Google Gemini and Vertex AI, Anthropic, OpenAI, Azure OpenAI, OpenAI-compatible servers, OpenRouter, Ollama, and Amazon Bedrock.

Add optional extras when you want the Google Gemini SDK, A2A 1.0 support, ACP WebSocket clients and bridging, or queued background turns:

=== "uv"

    ```bash
    uv add "litestar-mcp[google-genai]"
    uv add "litestar-mcp[a2a]"
    uv add "litestar-mcp[acp]"
    uv add "litestar-mcp[queues]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[google-genai]"
    pip install "litestar-mcp[a2a]"
    pip install "litestar-mcp[acp]"
    pip install "litestar-mcp[queues]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[google-genai]"
    pdm add "litestar-mcp[a2a]"
    pdm add "litestar-mcp[acp]"
    pdm add "litestar-mcp[queues]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[google-genai]"
    poetry add "litestar-mcp[a2a]"
    poetry add "litestar-mcp[acp]"
    poetry add "litestar-mcp[queues]"
    ```


## Guides in This Section

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3>Agent Runtime and Turn Budgets</h3>
      <p>Define agents and tools, enforce turn and timeout limits, pick a model provider, and run offline tests.</p>
    </div>
    <a href="runtime-and-budgets.md">Runtime &amp; Budgets &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Agent Groups and Handoffs</h3>
      <p>Route requests from a coordinator to focused specialist agents inside one shared session and budget.</p>
    </div>
    <a href="groups-and-handoffs.md">Groups &amp; Handoffs &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Sessions and SSE Streaming</h3>
      <p>Serve live chat streams over HTTP, isolate user history, and swap in shared session storage.</p>
    </div>
    <a href="sessions-and-streaming.md">Sessions &amp; Streaming &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Protocol Bridges</h3>
      <p>Connect Litestar MCP routes, remote MCP servers, local agents, A2A endpoints, and ACP clients.</p>
    </div>
    <a href="protocol-bridges.md">Protocol Bridges &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>A2A Protocol and HTTP+JSON</h3>
      <p>Expose an A2A 1.0 server with public agent card discovery, JSON-RPC, and REST routes inside Litestar.</p>
    </div>
    <a href="a2a-protocol.md">A2A Protocol &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Multi-Tenant A2A Routing</h3>
      <p>Resolve tenant names from payloads, paths, or headers and enforce owner-scoped task isolation.</p>
    </div>
    <a href="multi-tenancy.md">Multi-Tenant Routing &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Agent Client Protocol</h3>
      <p>Serve editors and terminal clients over ACP WebSocket, stdio, or HTTP, or call external ACP agents.</p>
    </div>
    <a href="acp.md">ACP Guide &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Queued Agent Turns</h3>
      <p>Move long-running agent turns onto background workers with reconnectable SSE stream replay.</p>
    </div>
    <a href="../queues/queued-agent-turns.md">Queued Turns &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Durable Workflows</h3>
      <p>Chain Python functions and agent steps into branching graphs that run in process or on queue workers.</p>
    </div>
    <a href="../queues/durable-workflows.md">Durable Workflows &rarr;</a>
  </div>
</div>

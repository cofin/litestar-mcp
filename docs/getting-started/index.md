---
title: Getting Started
---

# Getting Started with Litestar MCP

Use `litestar-mcp` to expose an existing Litestar API over MCP, write a standalone MCP server, or run multi-agent services inside Litestar.

---

## Pick Your Path

Start with the guide that matches what you are building today:

1. **Expose an existing API**: Follow the [5-Minute Quickstart](quickstart.md), then read [Marking Routes](../learn/marking-routes.md).
2. **Build a standalone server**: Use the [Standalone MCP App](standalone.md) guide for a dedicated tool server.
3. **Connect to remote MCP servers**: Read [Multi-Transport Client](../learn/multi-transport-client.md) to call upstream tools from Python.
4. **Secure with OAuth and deploy**: Configure [OAuth 2.1](../security/oauth.md) and plan rollouts with [Deployment](../security/deployment.md).
5. **Build agents, A2A, and ACP services**: Start with [Agents & Protocols](../agents/index.md).

---

## Entry Points at a Glance

| Style | Primary Class | Best For |
| :--- | :--- | :--- |
| **Litestar Plugin** | `LitestarMCP` | Exposing routes from an existing Litestar app while keeping shared auth, guards, and dependency injection |
| **Standalone Wrapper** | `MCP` | Dedicated MCP servers and local stdio tools authored with decorators |
| **Agent Runtime** | `AgentRuntime` | Multi-turn agents, specialist handoffs, streaming chat, and A2A or ACP endpoints |

=== "Litestar Plugin"

    ```python title="framework_litestar.py"
    --8<-- "docs/examples/snippets/framework_litestar.py:example"
    ```

=== "Standalone MCP Wrapper"

    ```python title="standalone_minimal.py"
    --8<-- "docs/examples/snippets/standalone_minimal.py:example"
    ```

---

## Guides in This Section

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3>Installation and Extras</h3>
      <p>Install the base package and add optional extras for queues, OAuth, tracing, A2A, ACP, or Gemini models.</p>
    </div>
    <a href="installation/">Installation &amp; Extras &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Five-Minute Quickstart</h3>
      <p>Attach the plugin to a Litestar app, mark two routes, start the dev server, and run a tool from the terminal.</p>
    </div>
    <a href="quickstart/">5-Minute Quickstart &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Standalone MCP App</h3>
      <p>Author a dedicated server with tool, resource, and prompt decorators and serve it over HTTP or stdio.</p>
    </div>
    <a href="standalone/">Standalone MCP App &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Core Concepts</h3>
      <p>See how in-memory ASGI dispatch, plugin ordering, dependency injection, and tag filtering work together.</p>
    </div>
    <a href="concepts/">Core Concepts &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Local Dev and Testing</h3>
      <p>Run the live-reload inspector, validate schemas, register desktop hosts, and test tools and agents in pytest.</p>
    </div>
    <a href="dev-and-testing/">Local Dev &amp; Testing &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>Architecture and Examples</h3>
      <p>Explore interactive subsystem diagrams, the ten-variant Notes reference apps, and single-file uv scripts.</p>
    </div>
    <a href="../architecture/">Architecture &amp; Examples &rarr;</a>
  </div>
</div>

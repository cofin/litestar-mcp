---
title: API Reference
---

# API Reference

This reference documents the public Python API, CLI commands, and contributor workflow for `litestar-mcp`. Every class, protocol, struct, decorator, and function is generated from source signatures and docstrings.

## Package Layout

Optional integrations are split into focused subpackages so extra dependencies load only when your app uses them.

| Package | Extra | Role |
| :--- | :--- | :--- |
| `litestar_mcp` | Base | Top-level exports and lazy access to optional plugins, composition helpers, and clients |
| `litestar_mcp.core` | Base (`opentelemetry` optional) | Shared tools, tool context, JSON-RPC models, SSE logging, schemas, tracing, and exceptions |
| `litestar_mcp.mcp` | Base (`oauth` optional) | MCP server plugin, discovery registry, sessions, tasks, skills, middleware, proxies, and transports |
| `litestar_mcp.mcp.auth` | `litestar-mcp[oauth]` | OAuth 2.1 resource server metadata, token verifiers, provider presets, and PKCE proxy |
| `litestar_mcp.cli` | Base | Local dev server launcher, offline inspection reports, and host configuration installer |
| `litestar_mcp.queues` | `litestar-mcp[queues]` | Distributed MCP tasks, durable DAG workflows, and queued agent turns on `litestar-queues` |
| `litestar_mcp.agent` | Base (`google-genai` / `a2a` optional) | Multi-turn agent runtime, budgets, sessions, model providers, in-process workflows, and bridges |
| `litestar_mcp.a2a` | `litestar-mcp[a2a]` | A2A 1.0 plugin serving agent cards, JSON-RPC 2.0, and HTTP+JSON routes |
| `litestar_mcp.acp` | Base (`acp` for WS client/bridge) | Agent Client Protocol plugin, WebSocket and stdio transports, outbound client, and proxy |
| `litestar_mcp.utils` | Base | Route decorators, schema description bounds checks, and signature helpers |

## Reference Chapters

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3><a href="plugin-and-config.md">Plugin &amp; Configuration</a></h3>
      <p>MCP plugin lifecycle, configuration structs, option keys, session records, and protocol constants.</p>
    </div>
    <a href="plugin-and-config.md">Plugin &amp; Config API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="request-state-and-sessions.md">Standalone MCP &amp; Runtime</a></h3>
      <p>Standalone app wrapper, request-state confirmation stores, tool-call hooks, and HTTP transport handlers.</p>
    </div>
    <a href="request-state-and-sessions.md">Standalone &amp; Runtime API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="primitives-and-skills.md">Primitives &amp; Registry</a></h3>
      <p>Route decorators, URI classification, skill catalog filtering, discovery registry, and request context.</p>
    </div>
    <a href="primitives-and-skills.md">Primitives &amp; Registry API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="skills.md">Controllers, Skills &amp; Content</a></h3>
      <p>Class-based prompt and skill controllers, filesystem skill sources, and structured content return types.</p>
    </div>
    <a href="skills.md">Controllers &amp; Skills API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="core-and-observability.md">Core Primitives &amp; Observability</a></h3>
      <p>Tool primitives, tool context, OpenTelemetry tracing, JSON helpers, SSE logging, schemas, and exceptions.</p>
    </div>
    <a href="core-and-observability.md">Core &amp; Observability API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="oauth-and-middleware.md">OAuth 2.1, Middleware &amp; Readiness</a></h3>
      <p>OAuth 2.1 resource server auth, token verifiers, PKCE proxy, JSON-RPC middleware, and readiness checks.</p>
    </div>
    <a href="oauth-and-middleware.md">OAuth &amp; Middleware API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="composition-and-openapi.md">Composition, Proxy &amp; OpenAPI</a></h3>
      <p>Layered providers, reversible transforms, sandboxed code mode, remote proxies, and OpenAPI import.</p>
    </div>
    <a href="composition-and-openapi.md">Composition &amp; OpenAPI API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="multi-transport-clients.md">Multi-Transport Clients &amp; OAuth</a></h3>
      <p>Unified outbound MCP transports, config loaders, multi-server client groups, and client OAuth storage.</p>
    </div>
    <a href="multi-transport-clients.md">Clients &amp; OAuth API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="completions-elicitation-and-cli.md">Completions &amp; Elicitation</a></h3>
      <p>Pluggable completion callbacks, completion registry, and declarative form and URL elicitation types.</p>
    </div>
    <a href="completions-elicitation-and-cli.md">Completions &amp; Elicitation API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="ui-and-aistudio.md">Generative UI &amp; AI Studio Export</a></h3>
      <p>A2UI v1.0 MCP and A2A extensions, dual-surface UI builders, and AI Studio project export.</p>
    </div>
    <a href="ui-and-aistudio.md">UI &amp; AI Studio API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="tasks-and-queues.md">Tasks, Queues &amp; Workflows</a></h3>
      <p>MCP task runtime and stores, queue-backed task execution, durable workflows, and queued agent turns.</p>
    </div>
    <a href="tasks-and-queues.md">Tasks &amp; Queues API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="agents-and-workflows.md">Agents, Sessions &amp; Workflows</a></h3>
      <p>Agent and group specs, guarded runtime, chat controller, session stores, and DAG workflows.</p>
    </div>
    <a href="agents-and-workflows.md">Agents &amp; Workflows API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="model-providers.md">Model Providers &amp; Resilience</a></h3>
      <p>Built-in model providers, capability metadata, generation options, failover, and HTTP transports.</p>
    </div>
    <a href="model-providers.md">Model Providers API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="a2a-and-bridges.md">A2A 1.0, Bridges &amp; Transports</a></h3>
      <p>A2A plugin and config, MCP and A2A bridges, in-process stdio runners, HTTP bridges, and client.</p>
    </div>
    <a href="a2a-and-bridges.md">A2A &amp; Bridges API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="acp.md">Agent Client Protocol (ACP)</a></h3>
      <p>ACP plugin, service, Streamable HTTP connections, outbound client, workspace handlers, proxy, and bridges.</p>
    </div>
    <a href="acp.md">ACP API &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="cli.md">CLI Reference</a></h3>
      <p>Command reference and planning models for the MCP and ACP CLI command groups.</p>
    </div>
    <a href="cli.md">CLI Reference &rarr;</a>
  </div>
  <div class="lm-card">
    <div>
      <h3><a href="contributing.md">Contributing Guide</a></h3>
      <p>Workspace setup, test and conformance suites, static checks, coding conventions, and docs builds.</p>
    </div>
    <a href="contributing.md">Contributing Guide &rarr;</a>
  </div>
</div>

## Release History

See the [Changelog](../changelog.md) for release notes and changes from `v0.1.0` through `v0.25.0`.

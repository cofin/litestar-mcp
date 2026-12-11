---
title: MCP Core Overview
---

# MCP Core Overview

`litestar-mcp` turns a Litestar app or standalone server into a Model Context Protocol endpoint without duplicating handlers, validation, or dependency injection.

## Control Hierarchy at a Glance

MCP splits server capabilities by who decides to use them:

| Primitive | Who Triggers It | What It Does |
| :--- | :--- | :--- |
| **Tools** | Model calls | Runs actions or queries with validated JSON inputs and typed outputs. |
| **Resources** | App reads | Serves read-only data, schemas, files, or UI bundles by URI. |
| **Prompts** | User picks | Returns reusable conversation templates with optional arguments. |
| **Skills** | On-demand guides | Publishes versioned `SKILL.md` runbooks and reference files read as needed. |

Every primitive runs through your existing Litestar router, guards, middleware, and dependency providers.

--8<-- "tools/docs/includes/diagram-primitives-and-discovery.html"

For Streamable HTTP negotiation, sessions, subscriptions, and protocol headers, read [Discovery and Streamable HTTP](discovery.md).

## Guides in This Section

<div class="lm-grid">
  <div class="lm-card">
    <div><h3>Configuration</h3><p>Set base paths, tag filters, output schemas, tasks, skills, and tool callbacks with MCPConfig.</p></div>
    <a href="configuration/">Configuration &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Marking Routes and Decorators</h3><p>Compare route keyword arguments with dedicated decorators, common opt keys, and dependency stripping.</p></div>
    <a href="marking-routes/">Marking Routes &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Tools and Annotations</h3><p>Publish tools with inferred HTTP annotations, structured outputs, binary content blocks, and clear error responses.</p></div>
    <a href="tools/">Tools &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Resources and URI Templates</h3><p>Serve static URIs, parameterized templates, binary payloads, UI bundles, and live change notifications.</p></div>
    <a href="resources/">Resources &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Prompts and Prompt Controllers</h3><p>Author standalone templates, route-bound prompts, and class-based prompt suites with shared guards.</p></div>
    <a href="prompts/">Prompts &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Agent Skills</h3><p>Serve static SKILL.md folders, dynamic request-aware skill sources, prompt projections, and skill controllers.</p></div>
    <a href="skills/">Agent Skills &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Completions and Elicitation</h3><p>Add argument autocomplete callbacks and declarative user input rounds with signed single-use state.</p></div>
    <a href="completions-and-elicitation/">Completions &amp; Elicitation &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Generative UI and AI Studio</h3><p>Build dual A2UI and MCP App surfaces and export ready-to-run AI Studio Build web projects.</p></div>
    <a href="generative-ui-and-aistudio/">Generative UI &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Composition and Transforms</h3><p>Mount modular sub-servers, rename tools, filter by caller or version, and shrink large catalogs with CodeMode.</p></div>
    <a href="composition-and-transforms/">Composition &amp; Transforms &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Proxies and OpenAPI Import</h3><p>Proxy remote MCP servers and import local OpenAPI specs with outbound host and header controls.</p></div>
    <a href="proxies-and-openapi/">Proxies &amp; OpenAPI &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Discovery and Streamable HTTP</h3><p>Compare stateless 2026-07-28 discovery with session-backed 2025 Streamable HTTP streams and headers.</p></div>
    <a href="discovery/">Discovery &amp; HTTP &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Stdio and HTTP Bridge</h3><p>Run local in-process stdio servers, proxy desktop hosts to remote apps, and export tool specs in CI.</p></div>
    <a href="stdio-and-bridge/">Stdio &amp; Bridge &rarr;</a>
  </div>
  <div class="lm-card">
    <div><h3>Multi-Transport Clients</h3><p>Call remote HTTP, stdio, and legacy SSE servers through one async client with OAuth token refresh.</p></div>
    <a href="multi-transport-client/">Multi-Transport Clients &rarr;</a>
  </div>
</div>

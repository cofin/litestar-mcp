---
title: System Architecture & Interactive Diagrams
---

# Architecture

`litestar-mcp` runs MCP servers, background tasks, durable workflows, multi-agent runtimes, and A2A endpoints inside one Litestar app. Each diagram below shows how a subsystem fits together and links to its guide and API reference.

---

## Request Pipeline

The mounted `/mcp` endpoint handles both stateless and session-aware Streamable HTTP clients on the same route. Terminal tools such as `stdio`, `bridge`, `inspect`, and `list-tools` reuse the same discovery data and app lifespan.

When a client calls a tool or prompt, the MCP router dispatches an in-memory ASGI request through Litestar. Your auth middleware, route guards, dependency providers, validation, and tracing run on every call.

--8<-- "tools/docs/includes/diagram-request-pipeline.html"

- **Guides**: [Core Concepts](../getting-started/concepts.md) · [Streamable HTTP & Discovery](../learn/discovery.md) · [Stdio & HTTP Bridge](../learn/stdio-and-bridge.md)
- **Reference**: [Plugin & Config](../reference/plugin-and-config.md)

---

## Primitives and Discovery

At startup, `LitestarMCP` scans marked route handlers, prompt controllers, skill controllers, and configured skill sources to build the server catalog.

Input and output schemas are generated from Python type annotations while internal dependencies stay hidden from clients. Static resources, URI templates, prompts, and Agent Skills compile from the same startup pass.

--8<-- "tools/docs/includes/diagram-primitives-and-discovery.html"

- **Guides**: [Marking Routes](../learn/marking-routes.md) · [Tools & Annotations](../learn/tools.md) · [Resources & Templates](../learn/resources.md) · [Prompts](../learn/prompts.md) · [Agent Skills](../learn/skills.md)
- **Reference**: [Primitives & Skills API](../reference/primitives-and-skills.md)

---

## Tasks and Queues

Any tool can run asynchronously as a background MCP task so long operations do not block an HTTP request. Task state, progress updates, and session log levels are stored in a shared Litestar store namespace.

By default, tasks run in process inside an AnyIO task group for local development and single-worker apps. When paired with `litestar-queues`, `QueueTaskExecutor` snapshots caller identity and dispatches work to background replicas with cancellation and multi-turn resume support.

--8<-- "tools/docs/includes/diagram-mcp-tasks-and-queues.html"

- **Guides**: [MCP Tasks](../queues/mcp-tasks.md) · [Distributed Task Queues](../queues/distributed-task-queues.md) · [Multi-Replica Deployment](../security/deployment.md)
- **Reference**: [Tasks & Queues API](../reference/tasks-and-queues.md)

---

## Durable Workflows

`DynamicWorkflow` describes a directed graph of Python callables or agent steps with explicit dependencies and optional branch conditions. The same graph runs in process through `WorkflowEngine` or across worker replicas through `DurableWorkflowEngine`.

Each completed step writes its own record so parallel branches never overwrite each other. Unique scheduling keys prevent duplicate execution, and a per-run watchdog recovers stalled work after worker restarts.

--8<-- "tools/docs/includes/diagram-durable-workflows.html"

- **Guides**: [Durable Workflows](../queues/durable-workflows.md) · [Tasks, Queues & Workflows Overview](../queues/index.md)
- **Reference**: [Tasks & Queues API](../reference/tasks-and-queues.md) · [Agents & Workflows API](../reference/agents-and-workflows.md)

---

## Agents and Bridges

`AgentRuntime` runs single agents and coordinator-specialist groups under clear turn, tool-call, and timeout budgets. Session stores isolate conversation history by caller, and built-in chat controllers stream updates over SSE.

Bidirectional bridges connect Litestar MCP tools, remote MCP servers, local agents, and A2A services while honoring tool visibility and filter settings.

--8<-- "tools/docs/includes/diagram-agent-runtime-and-bridges.html"

- **Guides**: [Agent Runtime & Budgets](../agents/runtime-and-budgets.md) · [Groups & Handoffs](../agents/groups-and-handoffs.md) · [Sessions & Streaming](../agents/sessions-and-streaming.md) · [Queued Agent Turns](../queues/queued-agent-turns.md) · [Protocol Bridges](../agents/protocol-bridges.md)
- **Reference**: [Agents & Workflows API](../reference/agents-and-workflows.md) · [A2A & Bridges API](../reference/a2a-and-bridges.md)

---

## A2A and Multi-Tenancy

`LitestarA2A` mounts the official A2A SDK inside Litestar with both JSON-RPC and REST bindings plus Agent Card discovery. Execution routes and discovery routes accept separate security options so cards can stay public while task endpoints require auth.

Tenant identity resolves in order from the request payload, the URL path parameter, or the tenant HTTP header.

--8<-- "tools/docs/includes/diagram-a2a-interoperability.html"

- **Guides**: [A2A Protocol](../agents/a2a-protocol.md) · [Multi-Tenant Routing](../agents/multi-tenancy.md) · [Litestar Security](../security/litestar-security.md)
- **Reference**: [A2A & Bridges API](../reference/a2a-and-bridges.md)

---

## Reference Examples

Every pattern above is backed by runnable reference apps and single-file `uv` scripts:

- [Notes Reference Examples Matrix](reference-examples.md): Compare the ten `advanced_alchemy` and `sqlspec` variants across auth modes and dependency injection containers.
- [Single-File uvx & PEP 723 Guide](uvx-and-pep723.md): Run single-file scripts with inline dependency metadata, `uvx`, and the stdio bridge.

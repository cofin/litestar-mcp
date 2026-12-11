---
title: Configuration
---

# Configuration

Configure `LitestarMCP` by passing an `MCPConfig` instance to the plugin. Defaults mount the endpoint at `/mcp` and read server metadata from your app's OpenAPI settings.

```python title="configuration_custom.py"
--8<-- "docs/examples/snippets/configuration_custom.py:example"
```

When you omit a config object, the plugin uses default values and discovers all marked routes automatically.

## Common Settings

Most apps only need a small set of options. See the [Plugin and Configuration Reference](../reference/plugin-and-config.md) for every field and default.

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `base_path` | `/mcp` | URL path where the Streamable HTTP endpoint mounts. |
| `name` | None | Server display name. Falls back to the OpenAPI title or Litestar MCP Server. |
| `include_operations` / `exclude_operations` | None | Allowlist or denylist of tool, resource, prompt, or skill names. |
| `include_tags` / `exclude_tags` | None | Allowlist or denylist of Litestar route tags. |
| `auto_output_schema` | False | Generate JSON output schemas from typed return annotations automatically. |
| `session_ttl_seconds` | 3600.0 | Lifetime in seconds for session-backed Streamable HTTP sessions. |
| `allowed_origins` | None | Extra browser origins accepted alongside the request host. Mismatches return HTTP 403. |
| `skills` | None | Enables Agent Skills from local folders or dynamic providers via `MCPSkillsConfig`. |
| `tasks` | None | Enables background MCP Tasks with a boolean or an `MCPTaskConfig` instance. |

Your live OpenAPI schema is always served at the built-in `litestar://openapi` resource even when the MCP routes are hidden from HTTP docs.

## Operation and Tag Filtering

Four config lists control which marked handlers appear in your server catalog. Excludes always override includes, and tag filters run before operation name filters:

1. Handlers carrying any excluded tag are hidden.
2. When included tags are set, handlers without a matching tag are hidden.
3. Primitives matching an excluded operation name are hidden.
4. When included operations are set, unmatched names are hidden.

These filters apply equally to catalog listings, direct calls, and Agent Skills. Calling a hidden primitive returns the same not-found error as an unknown name.

!!! warning "Filtering is not access control"
    Tag and operation filters shape global catalog visibility across the server. Use Litestar guards or Litestar Security for per-caller permissions. See [Authorization, Guards and Scopes](../security/authorization-and-scopes.md).

## Enabling Background Tasks

Pass `tasks=True` or an `MCPTaskConfig` instance to turn on background MCP Tasks:

```python title="configuration_tasks.py"
--8<-- "docs/examples/snippets/configuration_tasks.py:example"
```

When `QueuePlugin` is registered without a scoped task dependency provider, the plugin enables background tasks and selects `QueueTaskExecutor` automatically. Install the queues extra to run background tasks across worker processes:

=== "uv"

    ```bash
    uv add "litestar-mcp[queues]"
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[queues]"
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[queues]"
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[queues]"
    ```

See [MCP Tasks](../queues/mcp-tasks.md) and [Distributed Task Queues](../queues/distributed-task-queues.md) for queue options and worker setup.

## Enabling Agent Skills

Pass an `MCPSkillsConfig` instance to serve skill folders or request-aware skill providers:

```python title="configuration_skills.py"
--8<-- "docs/examples/snippets/configuration_skills.py:example"
```

See [Agent Skills](skills.md) for directory layout, prompt projection, and dynamic sources.

## Tool Call Hooks and Pagination

Attach `before_tool_call` or `after_tool_call` callbacks to record audit logs, timings, or custom metrics around every tool run:

```python title="configuration_tool_callbacks.py"
--8<-- "docs/examples/snippets/configuration_tool_callbacks.py:example"
```

Exceptions raised inside these hooks are logged and ignored so telemetry code never breaks a tool response.

Catalog list methods paginate sorted results using `list_page_size` (default 100) and return an opaque cursor when more entries remain.

## Next Steps

- [Marking Routes and Decorators](marking-routes.md): Expose handlers as tools, resources, or prompts.
- [Plugin and Configuration Reference](../reference/plugin-and-config.md): Complete option list for plugin, task, and skill configs.
- [Standalone MCP, Request State and Runtime Reference](../reference/request-state-and-sessions.md): Hooks and request-state API details.

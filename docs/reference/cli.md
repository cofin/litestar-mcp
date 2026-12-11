---
title: CLI Reference
---

# CLI Reference

Registering `LitestarMCP` attaches the `mcp` command group to the `litestar` CLI. Registering `LitestarACP` attaches `litestar acp stdio` and `litestar acp bridge`; see [Agent Client Protocol](../agents/acp.md) for ACP command flags and examples.

For full local development and transport walkthroughs, see [Local Dev & Testing](../getting-started/dev-and-testing.md) and [Stdio, HTTP Bridge & Tool Spec](../learn/stdio-and-bridge.md).

## Command Reference

--8<-- "tools/docs/generated/cli-reference.md"

## Quick Examples

Run common MCP workflows from the terminal:

```bash
litestar --app my_app.main:app mcp dev --inspector
litestar --app my_app.main:app mcp inspect --json --indent 2
litestar --app my_app.main:app mcp install claude-code --dry-run
litestar --app my_app.main:app mcp stdio --bearer-env MCP_API_TOKEN
litestar --app my_app.main:app mcp bridge --base-url http://127.0.0.1:8000
litestar --app my_app.main:app mcp export-tool-spec --output artifacts/mcp-tools.json
```

Run ACP editor sessions over stdio or bridge them to a WebSocket server (see [Agent Client Protocol](../agents/acp.md)):

```bash
litestar --app my_app.main:app acp stdio
litestar --app my_app.main:app acp bridge --base-url http://127.0.0.1:8000
```

## CLI Models

::: litestar_mcp.cli.dev.DevServerPlan

::: litestar_mcp.cli.inspect.InspectReport

::: litestar_mcp.cli.install.HostTargetSpec

::: litestar_mcp.cli.install.InstallPlan

::: litestar_mcp.cli.install.InstallResult

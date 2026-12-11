---
title: Contributing Guide
---

# Contributing Guide

This guide covers local workspace setup, repository layout, test and conformance suites, static checks, and the documentation build pipeline for `litestar-mcp`.

## Development Setup

You need Python 3.10 through 3.14 and `uv`. Node.js 24.18.1 is optional and only needed when running the MCP conformance suite via `make conformance` or `make conformance-queue`.

Clone the repository and install all runtime, optional extra, and development dependencies:

```bash
git clone https://github.com/cofin/litestar-mcp.git
cd litestar-mcp
make install
```

`make install` pins Python 3.10 for `.venv` and runs `uv sync --all-extras --dev`.

## Repository Structure

```text
litestar-mcp/
├── litestar_mcp/
│   ├── core/          # Shared tools, ToolContext, JSON-RPC, SSE, OpenTelemetry, serialization
│   ├── mcp/           # LitestarMCP, MCPConfig, HTTP routes, Registry, tasks, skills, auth, proxies, transports
│   ├── cli/           # Live dev server, offline inspect reports, host installer
│   ├── agent/         # Agent, AgentGroup, AgentRuntime, TurnBudget, sessions, providers, workflows, bridges
│   ├── queues/        # Optional litestar-queues tasks, durable workflows, and queued agent turns
│   ├── a2a/           # Optional A2A 1.0 plugin, JSON-RPC 2.0, and HTTP+JSON routes
│   ├── acp/           # Agent Client Protocol plugin, WebSocket/stdio/HTTP transports, client, proxy
│   └── utils/         # Route decorators, signature helpers, and description bounds checks
├── docs/              # Zensical documentation site and runnable docs/examples/
├── tests/             # Unit, integration, and conformance tests
└── tools/
    ├── ci/            # Snippet marker, PEP 723, and uvx validation scripts
    └── docs/          # Docstring scanner, CLI docs generator, postbuild, and artifact checks
```

## Running Tests and Conformance

### Unit, Integration, and Example Suites

```bash
make test
make coverage
make validate-examples
uv run pytest tests/unit/test_plugin.py --no-cov -q
```

### Protocol Conformance

Protocol compliance runs against the pinned MCP conformance suite under both in-process and queue-backed task executors:

```bash
make conformance
make conformance-queue
```

If `nodenv` is installed, the `Makefile` selects Node.js 24.18.1 via `NODENV_VERSION`; otherwise it uses the active Node.js on `PATH`.

## Code Quality and Static Analysis

Run linting, formatting, type checking, and `slotscheck` before opening a pull request:

```bash
make lint
make check-all
```

`make lint` runs Ruff check and format, Mypy, Pyright, and `slotscheck`. `make check-all` runs lint, tests, and coverage together.

## Documentation Pipeline

The docs site builds API chapters from source docstrings, generates CLI reference tables from Click commands, and verifies `objects.inv`, `llms.txt`, `llms-full.txt`, and redirects:

```bash
make docs-scan
make docs-cli
make docs
make docs-check
make docs-serve
```

## Coding Standards

1. **Type Annotations**: Use built-in generics (`list`, `dict`, `tuple`, `set`) and PEP 604 unions (`T | None`). Never add `from __future__ import annotations` in `litestar_mcp` or `docs/examples` modules where Litestar inspects annotations at runtime.
2. **Data Models**: Prefer `msgspec.Struct` for config, metadata, spec, and wire payloads. Apply `frozen=True` on immutable snapshots, and reserve `gc=False` for acyclic scalar or tuple hot-path frames.
3. **Docstrings**: Use Google-style docstrings on public modules, classes, methods, and functions. Document class attributes with PEP 257 trailing attribute docstrings instead of repeating an `Attributes:` table.
4. **No Inline Comments**: Put design context in module, class, or function docstrings rather than inline `#` comments.
5. **Line Length**: Keep lines within 120 characters.

## Pull Request Checklist

1. Create a feature branch from `main`.
2. Add or update unit tests in `tests/` and runnable snippets in `docs/examples/` for user-visible changes.
3. Confirm `make lint`, `make test`, `make validate-examples`, and `make docs-check` pass with zero errors.
4. Open a pull request summarizing what changed and why.

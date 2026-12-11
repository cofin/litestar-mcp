---
title: Installation & Extras
---

# Installation and Extras

`litestar-mcp` requires Python 3.10 or newer and Litestar 2.23 or newer. The base install stays small so you only add the protocol, auth, or queue integrations your service uses.

---

## Base Package

The base install includes the Litestar plugin, the standalone server wrapper, Streamable HTTP and stdio transports, skills, CLI commands, in-process tasks, and the agent runtime.

=== "uv"

    ```bash
    uv add litestar-mcp
    ```

=== "pip"

    ```bash
    pip install litestar-mcp
    ```

=== "pdm"

    ```bash
    pdm add litestar-mcp
    ```

=== "poetry"

    ```bash
    poetry add litestar-mcp
    ```

---

## Optional Extras

Install optional extras when you need distributed queues, OAuth JWT helpers, tracing, or additional agent protocols:

| Extra | Packages Added | What It Enables |
| :--- | :--- | :--- |
| `a2a` | `a2a-sdk>=1.1.4`, `protobuf>=5.29.5` | Agent2Agent server plugin (`LitestarA2A`), REST bindings, and agent bridges |
| `acp` | `websockets>=15.0` | Agent Client Protocol plugin (`LitestarACP`), client, stdio runner, and WebSocket bridge |
| `google-genai` | `google-genai>=2.29.0` | Google GenAI model adapter (`GoogleGenAIClient`) for the agent runtime |
| `oauth` | `pyjwt[crypto]>=2.10.1` | OAuth 2.1 JWT verification and authorization proxy helpers |
| `opentelemetry` | `opentelemetry-api>=1.20.0` | OpenTelemetry span emission via `TelemetryConfig` |
| `queues` | `litestar-queues>=0.13.0` | Distributed MCP tasks, durable workflows, and queued agent turns |
| `all` | All six extras above | Every optional integration in one install |

---

## Installing Extras

Pass one extra name, combine several with commas, or install `all` alongside an ASGI server such as `uvicorn`:

=== "uv"

    ```bash
    uv add "litestar-mcp[oauth,opentelemetry]"
    uv add "litestar-mcp[all]" uvicorn
    ```

=== "pip"

    ```bash
    pip install "litestar-mcp[oauth,opentelemetry]"
    pip install "litestar-mcp[all]" uvicorn
    ```

=== "pdm"

    ```bash
    pdm add "litestar-mcp[oauth,opentelemetry]"
    pdm add "litestar-mcp[all]" uvicorn
    ```

=== "poetry"

    ```bash
    poetry add "litestar-mcp[oauth,opentelemetry]"
    poetry add "litestar-mcp[all]" uvicorn
    ```

---

## Next Steps

- [5-Minute Quickstart](quickstart.md): Mark two routes, start the dev server, and run your first tool.
- [Local Dev & Testing](dev-and-testing.md): Inspect schemas, register desktop hosts, and write pytest checks.

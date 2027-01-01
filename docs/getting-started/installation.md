---
title: Installation & Extras
---

# Installation and Extras

`litestar-mcp` requires Python 3.11 or newer and Litestar 2.25 or newer. The base install stays small so you only add the protocol, CLI, auth, or queue integrations your service uses.

---

## Base Package

The base install includes the Litestar plugin, the standalone server wrapper, Streamable HTTP and stdio transports, skills, in-process tasks, and the agent runtime. Install the `cli` extra to enable the Litestar MCP and ACP CLI commands.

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
| `a2a` | `a2a-sdk>=1.4.1`, `protobuf>=5.29.5` | Agent2Agent server plugin (`LitestarA2A`), REST bindings, and agent bridges |
| `acp` | `websockets>=15.0` | Agent Client Protocol plugin (`LitestarACP`), client, stdio runner, and WebSocket bridge |
| `cli` | `click` | Litestar MCP and ACP CLI commands (uses Rich and Rich Click automatically when installed) |
| `google-genai` | `google-genai>=2.29.0` | Google GenAI model adapter (`GoogleGenAIClient`) for the agent runtime |
| `httpx2` | `httpx2>=2.13.1` | Optional httpx2 backend for outbound HTTP clients (excluded from `all`) |
| `oauth` | `pyjwt[crypto]>=2.10.1` | OAuth 2.1 JWT verification and authorization proxy helpers |
| `opentelemetry` | `opentelemetry-api>=1.20.0` | OpenTelemetry span emission via `TelemetryConfig` |
| `queues` | `litestar-queues>=0.21.0` | Distributed MCP tasks, durable workflows, and queued agent turns |
| `all` | Every extra above except `httpx2` | Every optional integration except httpx2 in one install |

---

## Outbound HTTP and Custom CAs

litestar-mcp uses httpx (>=0.29,<1) by default and decodes streaming server-sent events with a built-in client SSE reader.

- **Using httpx2**: Pass httpx or httpx2 clients, transports, and auth objects directly, or install the `httpx2` extra and set `LITESTAR_MCP_HTTP_BACKEND=httpx2` for clients litestar-mcp creates. A2A and Google GenAI clients stay on httpx because those SDKs require it. Public type annotations reference httpx types, so static type checkers need a cast for httpx2 objects.
- **Private certificate authorities**: httpx uses the certifi CA bundle by default. Set `SSL_CERT_FILE` to point at an internal CA bundle when connecting to private endpoints.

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

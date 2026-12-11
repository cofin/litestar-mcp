---
title: Single-File uvx & PEP 723 Guide
---

# Single-File Examples

Every Notes example under `docs/examples/notes/` embeds its dependencies in a [PEP 723](https://peps.python.org/pep-0723/) script header. Running a file with `uv` creates an isolated environment and serves HTTP at `http://127.0.0.1:8000` with MCP mounted at `/mcp`.

---

## Running with uv

Launch any local variant from a repository checkout without syncing the workspace first:

```bash
uv run docs/examples/notes/sqlspec/no_auth.py
uv run docs/examples/notes/sqlspec/jwt_auth_dishka.py
uv run docs/examples/notes/advanced_alchemy/no_auth.py
```

You can also run a single file directly from GitHub without cloning the repo:

```bash
uv run https://raw.githubusercontent.com/cofin/litestar-mcp/main/docs/examples/notes/sqlspec/no_auth.py
```

---

## Ephemeral uvx Runs

Use `uvx` when you want to run a module from the installed package tree with explicit extra dependencies:

```bash
uvx --from litestar-mcp --with "litestar-mcp,sqlspec[aiosqlite],aiosqlite" python -m docs.examples.notes.sqlspec.no_auth
uvx --from litestar-mcp --with "litestar-mcp,advanced-alchemy,aiosqlite,dishka" python -m docs.examples.notes.advanced_alchemy.no_auth_dishka
uvx --from litestar-mcp --with "litestar-mcp,sqlspec[aiosqlite],aiosqlite,pyjwt,cryptography" python -m docs.examples.notes.sqlspec.jwt_auth
```

---

## Auth Environment Variables

The ten variants across `advanced_alchemy` and `sqlspec` cover four auth modes. Set the matching environment variables before starting protected variants:

| Auth Mode | Variants | Required Environment Variables |
| :--- | :--- | :--- |
| `no-auth` | `no_auth.py`, `no_auth_dishka.py` (both families) | None |
| `JWT` | `jwt_auth.py`, `jwt_auth_dishka.py` (both families) | `TOKEN_SECRET` (at least 32 characters) |
| `Cloud Run` | `sqlspec/cloud_run_jwt.py` | `TOKEN_SECRET`, optional `PORT` and `DB_PATH` |
| `IAP` | `sqlspec/google_iap.py` | `IAP_AUDIENCE`, optional `IAP_ISSUER` |

See the [Notes Reference Examples Matrix](reference-examples.md) for the full list of all ten module paths.

---

## Clients and Stdio Bridge

Point any Streamable HTTP MCP client at `http://127.0.0.1:8000/mcp`:

```json title="claude_desktop_config.json"
{
  "mcpServers": {
    "notes-demo": {
      "url": "http://127.0.0.1:8000/mcp",
      "transport": "http"
    }
  }
}
```

For desktop hosts that require a local stdio process, serve the app over stdio or bridge to a running HTTP server:

```bash
litestar --app my_app:app mcp stdio
litestar --app my_app:app mcp bridge
litestar mcp bridge --base-url http://127.0.0.1:8000 --endpoint /mcp
```

See [Streamable HTTP & Discovery](../learn/discovery.md) for raw HTTP request examples, or [Local Dev & Testing](../getting-started/dev-and-testing.md) for automatic host registration with `litestar mcp install`.

---

## Common Pitfalls

!!! warning "JWT variants require a signing secret"
    `jwt_auth.py`, `jwt_auth_dishka.py`, and `cloud_run_jwt.py` verify HS256 bearer tokens. Export `TOKEN_SECRET` with at least 32 characters before starting them, then call `POST /auth/login` to obtain a token.

!!! note "Cloud Run JWT and Google IAP work differently"
    `cloud_run_jwt.py` validates app-issued HS256 bearer tokens inside a Cloud Run container. `google_iap.py` trusts Google Identity-Aware Proxy upstream and checks Google's signed IAP assertion header.

!!! tip "Use locked dependencies in container images"
    Inline PEP 723 metadata works well for single-file demos and local testing. Container images such as `Dockerfile.cloud_run` should install from a lockfile with `uv sync --frozen --no-dev`.

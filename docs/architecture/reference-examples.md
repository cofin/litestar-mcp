---
title: Notes Reference Examples Matrix
---

# Reference Examples

The `docs/examples/notes/` directory contains ten runnable variants of the same Notes app. Each variant keeps the same MCP contract while swapping persistence, dependency injection, authentication, and deployment targets.

| Type | Name | Purpose |
| :--- | :--- | :--- |
| Tool | `list_notes` | List visible notes (public in `no-auth`, scoped by user in authenticated variants) |
| Tool | `create_note` | Create a note and save it in SQLite |
| Tool | `delete_note` | Delete a note by ID with owner checks in authenticated variants |
| Resource | `notes_schema` | Return JSON Schema metadata for the note payload |
| Resource | `app_info` | Return the active backend family, DI mode, and auth mode |

---

## Persistence Families

<div class="lm-grid">
  <div class="lm-card">
    <div>
      <h3>Advanced Alchemy Family</h3>
      <p>Builds the Notes app on SQLAlchemy ORM models, audit columns, and repository services with Litestar session lifecycle management.</p>
      <p><strong>Choose when:</strong> You want ORM models, audit timestamps, and repository helpers.</p>
    </div>
    <a href="https://github.com/cofin/litestar-mcp/blob/main/docs/examples/notes/advanced_alchemy/README.md">Advanced Alchemy Family README &rarr;</a>
  </div>

  <div class="lm-card">
    <div>
      <h3>SQLSpec Family</h3>
      <p>Builds the same Notes app with explicit async SQL queries and typed struct row mapping. Also includes the Cloud Run and Google IAP deployment variants.</p>
      <p><strong>Choose when:</strong> You want explicit SQL, typed rows, or cloud deployment blueprints.</p>
    </div>
    <a href="https://github.com/cofin/litestar-mcp/blob/main/docs/examples/notes/sqlspec/README.md">SQLSpec Family README &rarr;</a>
  </div>
</div>

---

## Variant Matrix

The two families provide ten runnable modules across four authentication tiers and two DI containers:

| Backend Family | Auth Mode | DI Container | Deployment Target | Module Path |
| :--- | :--- | :--- | :--- | :--- |
| `advanced_alchemy` | `no-auth` | Litestar `Provide` | Local demo | `docs/examples/notes/advanced_alchemy/no_auth.py` |
| `advanced_alchemy` | `no-auth` | Dishka | Local demo | `docs/examples/notes/advanced_alchemy/no_auth_dishka.py` |
| `advanced_alchemy` | `JWT` (HS256) | Litestar `Provide` | Local or ASGI | `docs/examples/notes/advanced_alchemy/jwt_auth.py` |
| `advanced_alchemy` | `JWT` (HS256) | Dishka | Local or ASGI | `docs/examples/notes/advanced_alchemy/jwt_auth_dishka.py` |
| `sqlspec` | `no-auth` | Litestar `Provide` | Local demo | `docs/examples/notes/sqlspec/no_auth.py` |
| `sqlspec` | `no-auth` | Dishka | Local demo | `docs/examples/notes/sqlspec/no_auth_dishka.py` |
| `sqlspec` | `JWT` (HS256) | Litestar `Provide` | Local or ASGI | `docs/examples/notes/sqlspec/jwt_auth.py` |
| `sqlspec` | `JWT` (HS256) | Dishka | Local or ASGI | `docs/examples/notes/sqlspec/jwt_auth_dishka.py` |
| `sqlspec` | `Cloud Run` (HS256 JWT) | Litestar `Provide` | Google Cloud Run | `docs/examples/notes/sqlspec/cloud_run_jwt.py` |
| `sqlspec` | `IAP` (Google ES256) | Litestar `Provide` | Cloud Run with Google IAP | `docs/examples/notes/sqlspec/google_iap.py` |

---

## Auth Modes

Each auth tier shows how `LitestarMCP` inherits the authentication middleware already configured on the Litestar app:

| Auth Mode | Identity Source | Login Endpoint | Recommended Use Case |
| :--- | :--- | :--- | :--- |
| `no-auth` | None (anonymous public demo) | None | Local exploration and schema checks on trusted machines |
| `JWT` | App-signed HS256 bearer token | `POST /auth/login` | Self-contained ASGI apps that manage their own login and tokens |
| `Cloud Run` | App-signed HS256 bearer token from environment settings | `POST /auth/login` plus `/healthz` | Containerized Google Cloud Run apps that own JWT verification |
| `IAP` | Google Identity-Aware Proxy signed assertion header | Managed upstream by Google | Enterprise deployments behind Google Cloud Load Balancer or Cloud Run with IAP |

---

## Shared Helpers

All ten modules share two helper files under `docs/examples/notes/shared/`:

- `contracts.py` defines the shared note, input, delete result, app info, and schema structs.
- `auth.py` provides token minting, OAuth password bearer setup, the demo login controller, and IAP header verification middleware.

In the Dishka variants, `setup_dishka` registers the request-scoped note service. Litestar MCP hides Dishka parameters from the public tool schema and resolves them on each call.

See the [Single-File uvx & PEP 723 Guide](uvx-and-pep723.md) for launch commands, required environment variables, and stdio bridge setup.

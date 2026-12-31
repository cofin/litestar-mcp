---
title: Guards & Access Control
---

# Guards and Access Control

Authentication tells you who is calling. Litestar guards, dependency checks, and confirmation prompts decide what that caller is allowed to read or change.

Attach guards on `MCPConfig`, a controller, or an individual tool handler so HTTP and MCP traffic share the same access rules:

```python title="authorization_guard.py"
--8<-- "docs/examples/snippets/authorization_guard.py:example"
```

Raising `PermissionDeniedException` or `NotAuthorizedException` inside a guard stops execution before dependencies or tool logic run.

---

## Scopes vs Guards

Declaring `scopes` on `@mcp_tool` only publishes hints in `tools/list` so clients know which scopes to request. Runtime checks must always live in a guard or dependency.

| Mechanism | Purpose | Enforced at Runtime |
| :--- | :--- | :--- |
| `@mcp_tool(scopes=["report:read"])` | Advertises expected scopes in tool discovery | No (metadata only) |
| `guards=[require_scope]` | Checks caller identity and permissions before execution | Yes, on both HTTP and MCP |
| `MCPConfig(auth=required(...))` | Requires matching auth mechanisms via `litestar-security` | Yes, at the `/mcp` edge |

Also treat client-supplied request metadata from `MCPRequestContext.meta` as untrusted input. Always read caller identity, tenant, and permissions from authenticated Litestar request state.

---

## Object Ownership

Task and session isolation guarantees that a caller can only poll their own background tasks. It does not guarantee that the caller owns a `workspace_id`, `note_id`, or other record named in tool arguments.

Check ownership against the authenticated user inside a dependency provider or repository query:

```python title="domain_authorization.py"
--8<-- "docs/examples/snippets/domain_authorization.py:example"
```

---

## Confirming Sensitive Tool Calls

Enable `MCPRequestStateConfig` on `MCPConfig` when an authenticated tool pauses for approval with `confirm_tool_call`. The server binds an opaque continuation handle to the caller, tool name, and arguments, then consumes it once on retry.

```python title="confirm_action.py"
from litestar import delete
from litestar.di import NamedDependency
from litestar.params import FromPath

from litestar_mcp import (
    MCPConfig,
    MCPInputRequiredResult,
    MCPRequestContext,
    MCPRequestStateConfig,
    confirm_tool_call,
)

mcp_config = MCPConfig(tool_request_state=MCPRequestStateConfig())


@delete("/projects/{project_id:str}", mcp_tool="delete_project")
async def delete_project(
    project_id: FromPath[str],
    mcp_context: NamedDependency[MCPRequestContext],
) -> MCPInputRequiredResult | dict[str, str]:
    """Ask the user to confirm before deleting a project."""
    challenge = confirm_tool_call(
        f"Delete project {project_id}?",
        confirmation_id="delete-project",
        context=mcp_context,
    )
    if challenge is not None:
        return challenge
    return {"project_id": project_id, "status": "deleted"}
```

Use one confirmation check per call and treat client acceptance as a user prompt signal, not a replacement for authorization guards.

The default memory store expires pending handles after five minutes and caps pending entries per app. In multi-worker deployments, pass `RedisRequestStateStore` with an async Redis 6.2+ client, a shared namespace, and a stable secret of at least 32 bytes from your secret manager.

When subject IDs can overlap across issuers or tenants, configure an `owner_key` callback to build a composite owner ID from the authenticated request.

---

## Safe File Paths

Accepting raw filesystem paths like `{"path": "/etc/passwd"}` lets remote callers read files on your server instead of files on their own machine.

Prefer remote-safe input contracts instead of raw server paths:

| Pattern | Argument Shape | Why It Is Safer |
| :--- | :--- | :--- |
| **Inline content** | Text or size-bounded base64 bytes | Avoids server filesystem reads altogether |
| **App object IDs** | Record UUID or slug | Looked up through your database with ownership checks |
| **Object storage keys** | Bucket and prefix-checked key | Scoped to tenant prefixes with storage credentials |
| **Client pre-reading** | Local client reads the file first | Keeps file access on the user's machine |

If a local tool genuinely needs server-side file access, anchor it to an allowlisted root directory, call `Path.resolve()`, and verify `resolved_path.is_relative_to(allowed_root)` before opening the file.

For Agent Skills directories, `litestar-mcp` rejects symlinks, dotfiles, and path traversal and verifies file digests on every read. See [Agent Skills](../learn/skills.md) for skill containment and manifest details.

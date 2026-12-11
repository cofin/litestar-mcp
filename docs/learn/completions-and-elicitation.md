---
title: Completions & Declarative Elicitation
---

# Completions & Declarative Elicitation

`litestar-mcp` supports interactive MCP workflows through two complementary primitives: pluggable `completion/complete` callbacks for prompt and resource template arguments, and declarative multi-round tool-result (MRTR) elicitation (`Elicit` and `Resolve`) backed by HMAC-signed single-use request state (`MCPRequestStateConfig`).

For full API signatures, see [Completions, Elicitation & CLI API](../reference/completions-elicitation-and-cli.md). For prompt and resource definitions, see [Prompts & PromptController](prompts.md) and [Resources & URI Templates](resources.md).

## End-to-End Example

A single application can declare completion callbacks with `@mcp_completion` and declarative form elicitation with `Annotated[T, Elicit(...)]` while sealing continuations through `MCPRequestStateConfig`:

```python title="docs/examples/snippets/completions_and_elicitation.py"
--8<-- "docs/examples/snippets/completions_and_elicitation.py:example"
```

## Pluggable Argument Completions

When a client sends `completion/complete` targeting a prompt (`ref/prompt`) or RFC 6570 resource template (`ref/resource`), `MCPHandlerService.completion_complete` looks up a matching handler in `CompletionRegistry`, injects any requested completion metadata and DI dependencies, and enforces the 100-item protocol cap.

### Registering Completion Callbacks

Register completion handlers using any of four equivalent entrypoints:

1. **Decorator plus config**: Decorate a sync or async callable with `@mcp_completion(...)` and pass it to `MCPConfig(completions=[...])` or `LitestarMCP(completions=[...])`.
2. **Stacked decorators**: Apply multiple `@mcp_completion(...)` decorators to one function to serve multiple prompts or resource templates from a shared provider.
3. **Standalone decorator**: Use `@mcp.completion(...)` on a standalone `MCP` server to register the callback immediately on its underlying plugin.
4. **Imperative plugin registration**: Call `plugin.register_completion(fn, prompt=..., resource_template=..., argument=..., dependencies=...)` directly on `LitestarMCP`.

```python
from litestar_mcp import MCP, MCPConfig, mcp_completion

mcp = MCP()


@mcp.completion(resource_template="repo://{owner}/issues/{issue_id}", argument="owner")
async def complete_repo_owner(value: str) -> list[str]:
    owners = ("litestar-org", "cofin", "modelcontextprotocol")
    return [owner for owner in owners if owner.startswith(value)]


@mcp_completion(prompt="deploy_prompt", argument="env")
@mcp_completion(prompt="rollback_prompt", argument="env")
def complete_environment(value: str) -> list[str]:
    environments = ("production", "staging", "preview")
    return [env for env in environments if env.startswith(value)]


config = MCPConfig(completions=[complete_environment])
```

### Specificity Resolution Order

`CompletionRegistry.resolve` selects the most specific registration for `(ref, argument.name)` using a four-step fallback cascade:

| Priority | Reference Type | Target | Argument Name | Scope Matched |
| :--- | :--- | :--- | :--- | :--- |
| First | `ref/prompt` or `ref/resource` | Exact prompt name or template URI | Exact argument name | Single argument on one prompt or template |
| Second | `ref/prompt` or `ref/resource` | Exact prompt name or template URI | `None` | Any argument on that prompt or template |
| Third | `ref/prompt` or `ref/resource` | `None` | `None` | Kind-wide fallback for prompts or templates |
| Fourth | `None` | `None` | `None` | Global catch-all handler (`@mcp_completion`) |

Re-registering an identical `(ref_type, target, argument_name)` key replaces the earlier entry cleanly.

### Built-In Parameters and Dependency Injection

`CompletionRegistry.invoke` inspects your handler signature and binds both completion metadata and dependency injection parameters:

- **Completion parameters**: Declare `ref: CompletionRef`, `argument: CompletionArgument`, `context: CompletionContext`, `name: str`, `value: str`, `context_arguments: dict[str, str]`, `request: Request`, or `mcp_context: MCPRequestContext` by parameter name or type annotation.
- **Litestar and Dishka DI**: Use `Provide` (via `app.dependencies` or `dependencies={...}` on `@mcp_completion` / `register_completion`), `Dependency(skip_validation=True)`, or `FromDishka[T]` just as you would on route handlers and tools.
- **Sync and async callables**: `async def` handlers run directly on the event loop; synchronous callables run in a worker thread via `anyio.to_thread.run_sync`.

```python
from litestar.di import Provide

from litestar_mcp import CompletionContext, CompletionRef, mcp_completion


class EnvironmentCatalog:
    def matching(self, prefix: str, *, region: str | None) -> list[str]:
        candidates = ["us-east-1", "us-west-2", "eu-central-1"]
        if region == "eu":
            candidates = ["eu-central-1", "eu-west-1"]
        return [item for item in candidates if item.startswith(prefix)]


@mcp_completion(
    prompt="deploy_plan",
    argument="cluster",
    dependencies={"catalog": Provide(EnvironmentCatalog, sync_to_thread=False)},
)
async def complete_cluster(
    ref: CompletionRef,
    value: str,
    context: CompletionContext,
    catalog: EnvironmentCatalog,
) -> list[str]:
    del ref
    region = context.arguments.get("region")
    return catalog.matching(value, region=region)
```

### Normalization and the 100-Item Cap

`normalize_completion_result` and `CompletionResult.to_mcp_dict()` enforce the MCP `completion/complete` response contract (`MAX_COMPLETION_VALUES = 100`):

- **Accepted return shapes**: Return a `Sequence[str]`, a `CompletionResult(values=..., total=..., has_more=...)`, a mapping containing `"values"` (with optional `"total"` and `"hasMore"` or `"has_more"`), or `None` (normalized to zero values). Returning a bare `str` or `bytes` raises `TypeError`.
- **Automatic truncation**: When a handler yields more than 100 strings, `CompletionResult` slices `values` to the first 100 items, sets `"hasMore": True`, and sets `"total"` to at least `len(values)`.
- **Capability gating and filtering**: `server/discover` and `initialize` advertise `capabilities.completions: {}` whenever `CompletionRegistry.has_handlers` is `True`. Calls targeting prompts or resource templates excluded by `MCPConfig` filters return `{"completion": {"values": [], "total": 0, "hasMore": False}}`, and unhandled callback exceptions surface as JSON-RPC `INTERNAL_ERROR` (`-32603`).

## Declarative Tool Elicitation

Instead of writing manual `MCPInputRequiredResult` branching inside every interactive tool, annotate tool parameters with `Annotated[T, Elicit(...)]` or `Annotated[T, Resolve(fn)]`.

During `tools/list` schema compilation and `tools/call` argument validation, `litestar-mcp` automatically strips `Elicit`- and `Resolve`-annotated parameters from `inputSchema` so clients cannot spoof elicited answers inside tool `arguments`. At runtime, `resolve_declarative_elicitations` batches all pending challenges into a single `input_required` continuation, validates client `inputResponses`, converts accepted payloads via `msgspec.convert(..., strict=False)`, and injects the resolved values via `make_elicitation_dependency` before executing your handler.

### Form Mode and Flat Schema Generation

In default `"form"` mode, `Elicit(message, *, mode="form", requested_schema=None, ...)` uses `build_elicitation_schema` to emit a flat JSON Schema object under `elicitation/create`:

- **Structured types**: Pass a `msgspec.Struct`, `@dataclass`, or `TypedDict` with primitive fields (`str`, `int`, `float`, `bool`, `Literal`, `Enum`, nullable primitives, or string-enum arrays). Local `#/$defs/` references are inlined automatically, and nested objects or recursive schemas are rejected with `ValueError`.
- **Scalar types**: Pass a scalar annotation such as `Annotated[str, Elicit("Enter target branch")]` or `Annotated[bool, Elicit("Confirm?", mode="form")]`. `build_elicitation_schema` wraps the scalar into a single-property object keyed by the parameter name and unwraps the scalar before injecting it into your handler.
- **Explicit schema override**: Supply `requested_schema={"type": "object", "properties": {...}}` when you need custom titles, descriptions, or string-format hints.

```python
from typing import Annotated

import msgspec
from litestar import post

from litestar_mcp import Elicit


class ReleaseChecklist(msgspec.Struct):
    reason: str
    notify_channel: str = "#releases"


@post("/deployments/promote", mcp_tool="promote_deployment")
async def promote_deployment(
    release_id: str,
    checklist: Annotated[ReleaseChecklist, Elicit("Provide promotion details")],
) -> dict[str, object]:
    return {
        "release_id": release_id,
        "reason": checklist.reason,
        "notify_channel": checklist.notify_channel,
    }
```

### URL Mode for External Authorization

Use `mode="url"` when user input must happen outside the MCP client—such as OAuth consent, billing approval, or an external verification portal:

```python
from typing import Annotated

from litestar_mcp import Elicit, ElicitationResponse, tool


def build_auth_url(release_id: str, elicitation_id: str) -> str:
    return f"https://auth.example.com/approve/{release_id}?challenge={elicitation_id}"


@tool
async def authorize_release(
    release_id: str,
    grant: Annotated[
        ElicitationResponse,
        Elicit(
            "Complete out-of-band approval in your browser.",
            mode="url",
            url=build_auth_url,
        ),
    ],
) -> dict[str, object]:
    return {"release_id": release_id, "accepted": grant.accepted, "data": grant.data}
```

`Elicit(mode="url", url=...)` validates every static or dynamically built URL as an `http://` or `https://` URL with a host and no whitespace, generating a random 32-hex-character `elicitationId` unless you specify `elicitation_id="..."`.

### Custom Multi-Round Resolvers

When a parameter needs multi-step orchestration—such as querying an external service, issuing a dynamic challenge, or chaining multiple `MCPInputRequiredResult` rounds—attach `Annotated[T, Resolve(fn, *, request_key=None, mode=None)]`:

```python
from typing import Annotated, Any

from litestar_mcp import MCPInputRequiredResult, MCPRequestContext, Resolve, tool


async def resolve_ticket(
    context: MCPRequestContext,
    input_responses: dict[str, Any] | None = None,
) -> str | MCPInputRequiredResult:
    del context
    if isinstance(input_responses, dict) and "ticket" in input_responses:
        return str(input_responses["ticket"]["content"]["ticket_id"])
    return MCPInputRequiredResult(
        input_requests={
            "ticket": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "Enter the change ticket ID",
                    "requestedSchema": {
                        "type": "object",
                        "properties": {"ticket_id": {"type": "string"}},
                        "required": ["ticket_id"],
                    },
                },
            }
        }
    )


@tool
async def execute_change(ticket_id: Annotated[str, Resolve(resolve_ticket, mode="form")]) -> dict[str, str]:
    return {"ticket_id": ticket_id}
```

A `Resolve` callable receives any matching parameter names from `(context, mcp_context, arguments, input_responses, request_state)` as well as validated tool argument names. When multiple `Resolve` parameters issue continuation tokens on the same tool call, `resolve_declarative_elicitations` isolates each resolver's `request_state` transparently across rounds.

### Handling Responses, Declines, and Capabilities

Control how `"decline"` and `"cancel"` actions behave by choosing the annotated Python type and `required_on_decline`:

| Annotated Parameter Shape | Behavior on Accept | Behavior on Decline or Cancel |
| :--- | :--- | :--- |
| `Annotated[ElicitationResponse, Elicit(...)]` | Receives `ElicitationResponse(action="accept", content=..., data=...)` | Receives `ElicitationResponse` with `accepted == False` (unless `required_on_decline=True`) |
| Nullable type (`str` or `None`) with `Elicit(...)` | Receives converted domain value | Receives `None` (unless `required_on_decline=True`) |
| Non-nullable `T` with `Elicit(...)` | Receives converted domain value | Raises `ElicitationDeclinedError` and returns an `isError: True` tool result |

Before issuing any challenge, `resolve_declarative_elicitations` verifies `client_capabilities["elicitation"]` against each parameter's declared `mode` (`"form"` or `"url"`). If the client did not advertise support for that mode, `tools/call` fails fast with JSON-RPC error code `-32021` (`MISSING_REQUIRED_CLIENT_CAPABILITY`) and `data.requiredCapabilities`.

## Request State Sealing and Replay Protection

Configuring `MCPConfig(tool_request_state=MCPRequestStateConfig(...))` protects inline `tools/call` continuations (both declarative `Elicit`/`Resolve` challenges and imperative `confirm_tool_call()` / `MCPInputRequiredResult` flows) with HMAC-SHA256-signed, single-use server state managed by `RequestStateManager`:

- **Cryptographic binding**: Each issued `requestState` handle (`1.<nonce>.<hmac>`) is bound to the active `namespace`, resolved `owner_key` (defaulting to `context.owner_id`), tool name, and canonical hash of the original tool `arguments`. Replaying a handle as another caller, for another tool, or with altered arguments fails with JSON-RPC `INVALID_PARAMS` (`-32602`).
- **Single-use redemption**: `RequestStateManager.redeem` atomically consumes the stored `RequestStateRecord` before validating `inputResponses` and resuming execution, preventing double-submit races and expired-token replay after `ttl_seconds` (default `300`).
- **Shared multi-worker storage**: For multi-process deployments, configure `store=RedisRequestStateStore(redis_client)` paired with a stable `secret` (at least 32 bytes) and a non-empty `namespace`.

```python
import os

from litestar_mcp import MCPConfig, MCPRequestStateConfig, RedisRequestStateStore


def build_state_config(redis_client: object) -> MCPRequestStateConfig:
    return MCPRequestStateConfig(
        ttl_seconds=300,
        store=RedisRequestStateStore(redis_client),
        secret=os.environ["MCP_STATE_SECRET"].encode("utf-8"),
        namespace="billing-prod",
        owner_key=lambda ctx: ctx.owner_id,
    )


config = MCPConfig(tool_request_state=MCPRequestStateConfig(owner_key=lambda ctx: ctx.owner_id or ctx.client_id))
```

For imperative confirmation helpers, see [Plugin & Configuration API](../reference/plugin-and-config.md) and [Configuration & Route Filtering](configuration.md).

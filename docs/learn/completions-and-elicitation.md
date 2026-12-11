---
title: Completions & Elicitation
---

# Completions and Elicitation

Make your MCP server interactive with two built-in features: pluggable autocomplete callbacks for prompt and resource template arguments, and declarative `Elicit` and `Resolve` annotations for structured user input during tool calls.

--8<-- "tools/docs/includes/diagram-elicitation-and-completions.html"

```python title="completions_and_elicitation.py"
--8<-- "docs/examples/snippets/completions_and_elicitation.py:example"
```

## Completions

Clients call `completion/complete` to suggest valid argument values for prompts and resource templates. Register callbacks with `@mcp_completion` in `MCPConfig(completions=[...])`, `@mcp.completion(...)` on a standalone server, or `plugin.register_completion(...)`.

You can stack multiple completion decorators on one function to share suggestions across several prompts or templates:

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

When multiple handlers exist, Litestar picks the most specific match:

1. Exact prompt or resource template plus exact argument name.
2. Exact prompt or resource template for any argument.
3. Kind-wide fallback for all prompts or all resource templates.
4. Global catch-all handler with no target filter.

### Dependency Injection

Completion callbacks accept completion parameters such as value, name, reference, context, and request, plus standard Litestar `Provide` and Dishka dependencies. Synchronous callbacks run safely in a worker thread.

```python
from litestar.di import Provide

from litestar_mcp import CompletionContext, mcp_completion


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
    value: str,
    context: CompletionContext,
    catalog: EnvironmentCatalog,
) -> list[str]:
    region = context.arguments.get("region")
    return catalog.matching(value, region=region)
```

Return a sequence of strings, a `CompletionResult`, a dict containing values, or None. Per the MCP protocol, responses cap at 100 items; longer lists are truncated automatically with the has-more flag and full total count set.

## Elicitation

Instead of manually branching on `MCPInputRequiredResult` inside every interactive tool, annotate parameters with `Annotated[T, Elicit(...)]` or `Annotated[T, Resolve(fn)]`.

Elicited parameters are removed from the public tool input schema so callers cannot spoof answers in initial arguments. At runtime, pending prompts batch into one continuation round, validate accepted values, and inject typed objects into your handler.

### Form Mode

In default form mode, elicitation generates a flat JSON Schema from a `msgspec.Struct`, dataclass, typed dict, or scalar type. Nested objects are not allowed in MCP form schemas; pass `requested_schema` when you need custom titles or formats.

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
    return {"release_id": release_id, "reason": checklist.reason, "channel": checklist.notify_channel}
```

### URL Mode and Resolvers

Use `mode="url"` when user approval happens in an external browser flow such as OAuth consent or billing checkout. Pass either a static URL or a builder function accepting tool arguments and the generated elicitation ID:

```python
from typing import Annotated

from litestar_mcp import Elicit, ElicitationResponse, tool


def build_auth_url(release_id: str, elicitation_id: str) -> str:
    return f"https://auth.example.com/approve/{release_id}?challenge={elicitation_id}"


@tool
async def authorize_release(
    release_id: str,
    grant: Annotated[ElicitationResponse, Elicit("Approve in browser.", mode="url", url=build_auth_url)],
) -> dict[str, object]:
    return {"release_id": release_id, "accepted": grant.accepted, "data": grant.data}
```

When a parameter needs custom lookup logic or multiple interactive rounds, attach `Resolve`. Your resolver receives context, arguments, input responses, and request state, and returns either the final value or an input-required challenge.

### Declines and Capabilities

Choose the parameter's type annotation to control what happens when a user declines or cancels:

| Parameter Type | On Accept | On Decline or Cancel |
| :--- | :--- | :--- |
| `ElicitationResponse` | Full response with accepted set to True | Response with accepted set to False unless `required_on_decline=True` |
| Nullable type (T or None) | Converted typed value | None unless `required_on_decline=True` |
| Required non-null type | Converted typed value | Returns a tool error with `isError: true` |

If a client does not advertise support for the requested elicitation mode, the tool call fails immediately with a missing-capability JSON-RPC error.

## Continuation State

Enable `MCPConfig(tool_request_state=MCPRequestStateConfig(...))` to seal interactive continuations behind signed, expiring, single-use server state handles bound to the caller, tool name, and original arguments.

For signing secrets, Redis storage across workers, and imperative confirmation helpers, see [Confirming Sensitive Tool Calls](../security/authorization-and-scopes.md#confirming-sensitive-tool-calls).

## Next Steps

- [Completions, Elicitation and CLI Reference](../reference/completions-elicitation-and-cli.md): Full signatures for completions, elicitation, and resolvers.
- [Prompts and Prompt Controllers](prompts.md): Define prompts that pair with completion callbacks.
- [Resources and URI Templates](resources.md): Define URI templates that pair with completion callbacks.

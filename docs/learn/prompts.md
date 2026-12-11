---
title: Prompts & PromptController
---

# Prompts and Prompt Controllers

Prompts are reusable conversation templates chosen by users or clients. Unlike tools that run actions or resources that return data, prompts return structured chat messages ready for a model.

Author prompts as standalone `@mcp_prompt` functions, route-bound HTTP handlers, class-based `PromptController` suites, or projected Agent Skills.

```python title="marking_prompts.py"
--8<-- "docs/examples/snippets/marking_prompts.py:example"
```

## Defining Prompts

Use `@mcp_prompt` on a plain function when the template is MCP-only, then pass it to `LitestarMCP(prompts=[...])`. Tag an HTTP route with `mcp_prompt=True` when you want the same handler reachable over HTTP and MCP.

When you omit explicit argument metadata, Litestar inspects the function signature, hides injected dependencies, and reads parameter descriptions from the docstring. Pass `title`, `icons`, or `meta` on the decorator or route options to attach display metadata; route options override matching decorator keys.

```python
from litestar_mcp import PromptController, mcp_prompt, prompt


@mcp_prompt(
    "triage_incident",
    title="Triage Incident",
    meta={"category": "sre"},
)
def triage_incident(service: str) -> str:
    """Build an incident triage checklist for a target service."""
    return f"Review latency, error rates, and saturation for {service}."


class OpsPromptController(PromptController):
    prefix = "ops"

    @prompt(title="Release Readiness", meta={"stage": "production"})
    async def release_check(self, version: str) -> str:
        """Verify rollout checks for a scheduled release."""
        return f"Validate canary metrics and rollback plan for {version}."
```

## PromptController

Subclass `PromptController` to group related `@prompt` methods under one namespace with shared instructions, Litestar guards, and dependency injection:

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py:70:92"
```

Register a controller either in Litestar route handlers or via `MCPConfig(prompt_controllers=[...])`. Setting a prefix like `"coffee"` publishes methods as `coffee/welcome_customer` and `coffee/roast_notes`.

When `instructions` is set on the controller, Litestar prepends that text to the first user message returned by each prompt. Controller prompt methods run only through internal MCP dispatch and are never exposed as public HTTP routes.

## Arguments and Returns

Prompt callables can return several Python shapes, all converted into MCP prompt messages automatically:

| Return Shape | Wire Result |
| :--- | :--- |
| Plain string | Single user text message. |
| `PromptMessage` or list of messages | Preserves each role and content block in order. |
| Dict with a messages key | Used directly as the prompt result payload. |
| Single role and content dict | Wrapped into a one-message list. |

All wire arguments sent to a prompt must be strings. Missing required arguments, unknown names, or non-string values return an invalid-params error, while handler exceptions return an internal error.

## Skills as Prompts

Set `MCPSkillsConfig(expose_as_prompts=True)` to expose visible skill folders as zero-argument prompts automatically. Explicit prompts always take precedence if a name collides.

See [Agent Skills](skills.md) for skill catalog setup and [Controllers, Skills and Content Reference](../reference/skills.md) for prompt controller and message APIs.

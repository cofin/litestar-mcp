---
title: Agent Groups & Handoffs
---

# Agent Groups and Handoffs

Use `AgentGroup` when a task spans several areas of expertise. A coordinator agent greets the caller, decides who should handle the request, and hands off work to a specialist within the same turn budget and session.

```python title="coffee_group.py"
from litestar_mcp import tool
from litestar_mcp.agent import Agent, AgentGroup


@tool
def get_menu() -> dict[str, float]:
    """Return available drinks and prices."""
    return {"espresso": 3.50, "flat_white": 4.75}


barista = Agent(
    name="barista",
    description="Answers menu questions and prepares coffee orders.",
    instructions="Handle menu questions and drink customizations.",
    tools=[get_menu],
)

concierge = Agent(
    name="concierge",
    description="Greets customers and routes coffee questions to the barista.",
    instructions="Greet customers and hand coffee questions to the barista.",
)

coffee_group = AgentGroup(
    coordinator=concierge,
    specialists=[barista],
)
```

Every agent in a group must have a unique name, and the coordinator cannot also appear in the specialist list. Violations raise an error when the group is created.

---

## How Handoffs Work

When a group has at least one specialist, `AgentGroup` generates a `transfer_to_agent` tool for the coordinator. Its target parameter accepts only registered specialist names, so the model cannot invent an unknown target.

Creating a group never modifies the coordinator or specialist objects. You can reuse the same agent definition across several groups or standalone runtimes without leaking tools between them. Because `transfer_to_agent` is reserved for handoffs, custom tools cannot reuse that name.

During a turn, control moves from coordinator to specialist inside the same session lock:

| Step | What the Runtime Does | Stream Event |
| :--- | :--- | :--- |
| Coordinator turn | Calls the coordinator model with coordinator instructions, its tools, and `transfer_to_agent` | `thought`, `delta`, `tool_call` |
| Transfer call | Runs the handoff tool and appends the transfer record to the conversation history | `tool_result` |
| Active switch | Switches the active agent to the named specialist | `agent_transfer` |
| Specialist turn | Calls the specialist model with only that specialist's instructions and tools over the shared history | `tool_call`, `delta`, `complete` |

Four rules keep handoffs predictable:

- **Isolated instructions and tools**: Once control moves to a specialist, the prompt uses only that specialist's instructions, skills, and tools. The handoff tool is hidden from specialists.
- **Per-agent models**: Each specialist can bind its own model client, such as a fast model on the coordinator and a reasoning model on a specialist.
- **Shared turn budget**: Coordinator and specialist iterations draw from the same `TurnBudget`, preventing endless loops.
- **Clear attribution**: Every stored message, stream frame, and final response records the name of the agent that produced it.

---

## Coffee Shop Walkthrough

The runnable Coffee Shop app pairs a skill controller, a prompt controller, a Gemini model client, and a two-agent group inside one Litestar app:

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py"
```

Here is how the pieces fit together:

1. `BaristaSkillController` bundles the menu and ordering tools plus operational rules. Attaching it to the barista agent gives the agent both tools and instructions, while mounting it as a route handler also exposes those tools over MCP.
2. `CoffeePromptController` exposes greeting and tasting-note prompt templates on `/mcp`.
3. `setup_coffee_agent_group` wires the concierge coordinator to the barista specialist.
4. `AgentRuntime` registers the shared runtime used by `AgentChatController` for streaming chat, synchronous turns, and session history.

Next, see [Sessions & SSE Streaming](sessions-and-streaming.md) to persist conversations and stream events to clients, or check [Agents & Workflows API](../reference/agents-and-workflows.md) for every field.

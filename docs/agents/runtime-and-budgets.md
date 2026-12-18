---
title: Agent Runtime & Turn Budgets
---

# Agent Runtime

This guide shows how to define an agent with tools, bound execution with a turn budget, pick a model provider, and test turns offline.

```python title="run_agent.py"
import anyio
from litestar_mcp import tool
from litestar_mcp.agent import Agent, AgentRuntime, MockModelClient, ModelDelta, TurnRequest


@tool
def get_weather(city: str) -> dict[str, str]:
    """Return current weather for a city."""
    return {"city": city, "forecast": "Sunny, 22C"}


model = MockModelClient(
    responses=[
        [ModelDelta(event_type="tool_call", tool_name="get_weather", call_id="c1", arguments={"city": "Seattle"})],
        [ModelDelta(event_type="delta", text="It is Sunny and 22C in Seattle.")],
    ]
)
agent = Agent(
    name="weather_bot",
    description="Answers local weather questions.",
    instructions="Check the weather tool before answering.",
    tools=[get_weather],
    model=model,
)
runtime = AgentRuntime(agent)


async def main() -> None:
    """Run one agent turn and print the reply."""
    response = await runtime.run_turn(TurnRequest(user_message="Weather in Seattle?"))
    print(response.output)


anyio.run(main)
```

--8<-- "tools/docs/includes/diagram-agent-runtime-and-bridges.html"

---

## Agents and Tools

An `Agent` pairs system instructions with plain functions, decorated tools, or reusable `SkillController` classes. Registering `AgentRuntime` in your Litestar app plugins also provides the runtime dependency for chat controllers and custom routes.

Decorate functions or skill methods with `@tool` to build a JSON Schema and validate arguments at call time:

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py:24:68"
```

When the runtime builds a tool schema, it hides framework parameters so the model only sees real domain inputs:

- Annotate a parameter with `ToolContext` to receive the caller's user, tenant, roles, scopes, and session ID.
- Annotate a parameter with `Request` or `ASGIConnection` to access the incoming Litestar connection.
- Use Litestar `Provide`, `Dependency`, or Dishka `FromDishka` to inject services into tools without exposing them in the schema.
- Mix sync and async tool functions freely; sync tools run on a worker thread automatically.

Mount the runtime as a Litestar plugin alongside your controllers:

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py:120:126"
```

For full constructor fields on agents, tool context, and the runtime, see [Agents & Workflows API](../reference/agents-and-workflows.md) and [Core & Observability API](../reference/core-and-observability.md).

---

## Turn Budgets

Every turn runs inside a `TurnBudget` so a model loop cannot spin forever or hang an upstream request. Pass a custom budget to `AgentRuntime(agent, budget=...)` when you need tighter or looser limits:

| Limit | Default | Purpose |
| :--- | :--- | :--- |
| `max_turns` | 15 | Maximum model calls allowed inside a single user turn |
| `max_tool_calls` | 50 | Maximum tool executions allowed across all iterations of one turn |
| `timeout_seconds` | 300.0 | Total wall-clock deadline in seconds for streaming and tool calls |

All three numbers must be positive. When any limit trips, the runtime raises `BudgetExceededError`. Streaming endpoints emit an error frame before closing, and synchronous HTTP turns return HTTP 504 Gateway Timeout.

You can call the runtime directly from Python with `run_turn` for a final reply or `stream` for live frames. You can also pass a `compaction_hook` callback to summarize or trim long message histories before each model call.

---

## Model Providers

Pass any model adapter to an individual agent or as `default_model` on the runtime. All providers implement the `ModelClient` protocol and stream text, reasoning traces, tool calls, and token usage.

| Provider Class | Target API | Default Model | Package Requirement |
| :--- | :--- | :--- | :--- |
| `GoogleGenAIClient` | Gemini and Vertex AI via SDK | `gemini-4-hydrogen` | `litestar-mcp[google-genai]` |
| `GoogleProvider` | Gemini and Vertex AI over HTTP | `gemini-4-hydrogen` | Base package |
| `AnthropicProvider` | Anthropic Messages API with optional extended thinking | `claude-sonnet-5-5` | Base package |
| `OpenAIProvider` | OpenAI Responses API with optional reasoning config | `gpt-6.2-sol` | Base package |
| `AzureOpenAIProvider` | Azure OpenAI v1 Responses API by deployment name | `gpt-6.2-sol` | Base package |
| `OpenAICompatibleProvider` | Chat Completions | Per-profile (`gpt-6.2-sol` for `openai`) | Base package |
| `OpenRouterProvider` | OpenRouter with upstream provider routing policies | `google/gemini-4-hydrogen` | Base package |
| `OllamaProvider` | Local or remote Ollama servers with tool calling | `gemma4` | Base package |
| `BedrockProvider` | Amazon Bedrock ConverseStream with SigV4 or API keys | `global.anthropic.claude-sonnet-5-5` | Base package |

Import `GoogleGenAIClient` from `litestar_mcp.agent` and the eight HTTP providers from `litestar_mcp.agent.providers`. Both Google clients use Hydrogen by default. For more complex reasoning, pass `model="gemini-4-neon"` to either client.

For Azure, pass `deployment` if your deployment name differs from the default. For Bedrock, the default profile permits global routing. Pass a regional profile if your application requires one. For local Ollama, run `ollama pull gemma4` first.

`OpenAICompatibleProvider` selects the model by profile unless you pass `model`:

| Profile | Default model |
| :--- | :--- |
| `openai` | `gpt-6.2-sol` |
| `groq` | `openai/gpt-oss-120b` |
| `deepseek` | `deepseek-flash` |
| `mistral` | `mistral-large-latest` |
| `xai` | `grok-4.7` |
| `openrouter` | `google/gemini-4-hydrogen` |
| `vllm` | Pass the model name served by your deployment. |

For classification, `GeminiDecisionsClassifier` uses `gemini-decision-2`. `OpenAIDecisionsClassifier` uses `gpt-6-luna`, and `TypesafeDecisionsClassifier` uses `jev-latest`.

```python title="docs/examples/agent/coffee_shop_agent.py"
--8<-- "docs/examples/agent/coffee_shop_agent.py:94:118"
```

See [Model Providers & Resilience API](../reference/model-providers.md) for every provider option, reasoning config, and error class.

---

## Offline Testing

Use `MockModelClient` to test multi-step tool loops without API keys or network traffic. Pass one list of `ModelDelta` chunks per expected model call:

```python title="test_weather_agent.py"
from litestar_mcp import tool
from litestar_mcp.agent import Agent, AgentRuntime, MockModelClient, ModelDelta, TurnRequest


@tool
def get_temp(city: str) -> dict[str, int | str]:
    """Return sample temperature in Celsius."""
    return {"city": city, "celsius": 22}


async def verify_weather_turn() -> None:
    """Confirm the agent calls the tool and records prompt history."""
    mock = MockModelClient(
        responses=[
            [ModelDelta(event_type="tool_call", tool_name="get_temp", call_id="c1", arguments={"city": "Austin"})],
            [
                ModelDelta(event_type="thought", text="Reporting temperature for Austin."),
                ModelDelta(event_type="delta", text="Austin is 22C."),
                ModelDelta(event_type="usage", prompt_tokens=20, completion_tokens=8, thought_tokens=5),
            ],
        ]
    )
    runtime = AgentRuntime(Agent(name="weather", tools=[get_temp], model=mock))
    result = await runtime.run_turn(TurnRequest(user_message="How warm is Austin?"))
    assert result.output == "Austin is 22C."
    assert len(mock.call_history) == 2
```

Each entry in `call_history` stores the system instruction, message list, and tool list sent to the model. See [Local Dev & Testing](../getting-started/dev-and-testing.md) for full pytest patterns.

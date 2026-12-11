---
title: Sessions & SSE Streaming
---

# Sessions and SSE Streaming

Mount `AgentChatController` to expose streaming chat, synchronous turns, and session history over HTTP. Conversation history persists through a pluggable session store that keeps each user's sessions separate.

```python title="chat_app.py"
from litestar import Litestar
from litestar_mcp.agent import Agent, AgentChatController, AgentRuntime, MockModelClient, ModelDelta

model = MockModelClient(responses=[[ModelDelta(event_type="delta", text="Hello from Litestar.")]])
assistant = Agent(
    name="assistant",
    instructions="Answer technical questions concisely.",
    model=model,
)

app = Litestar(
    route_handlers=[AgentChatController],
    plugins=[AgentRuntime(assistant)],
)
```

--8<-- "tools/docs/includes/diagram-agent-streaming.html"

---

## Chat Endpoints

Mounting the chat controller adds three routes under `/agent` backed by the registered runtime:

| Route | Response Format | Behavior |
| :--- | :--- | :--- |
| `POST /agent/chat` | SSE stream | Streams live turn frames with automatic disconnect cleanup and 15-second keepalive pings |
| `POST /agent/turns` | JSON | Runs the turn to completion and returns output, messages, and token usage (HTTP 504 on timeout) |
| `GET /agent/sessions/{session_id}` | JSON | Returns saved messages for the caller's session, or HTTP 404 if missing |

Both POST routes accept a `ChatRequest` body with a required message string and an optional session ID to continue an existing conversation. To allow callers to send per-turn dynamic context, subclass the controller and set `allow_client_dynamic_context = True`.

---

## Streaming Events

Every SSE event encodes an `AgentStreamFrame` carrying a sequential event ID, turn ID, and event type. Turns emit seven core events: `session`, `thought`, `delta`, `tool_call`, `tool_result`, `agent_transfer`, and `complete`. Idle streams also emit ping keepalives, and failed turns end with an error event.

Use `iter_agent_stream` with an `httpx2` streaming response to decode SSE events directly into typed frames:

```python title="stream_client.py"
import httpx2
from litestar_mcp.agent import iter_agent_stream


async def stream_chat(client: httpx2.AsyncClient, prompt_text: str) -> str:
    """Stream an agent turn and return the concatenated assistant reply."""
    chunks: list[str] = []
    async with client.stream(
        "POST",
        "http://localhost:8000/agent/chat",
        json={"message": prompt_text},
    ) as response:
        async for frame in iter_agent_stream(response):
            if frame.event_type == "delta" and frame.text:
                chunks.append(frame.text)
            elif frame.event_type == "complete":
                break
    return "".join(chunks)
```

See [Agents & Workflows API](../reference/agents-and-workflows.md) for all stream frame fields and the full `SessionStore` protocol.

---

## Session Stores

The runtime acquires a per-session lock before loading history, running the turn, and saving new messages. Concurrent requests for the same session wait their turn instead of overwriting each other.

| Store Class | Backing Storage | Best For |
| :--- | :--- | :--- |
| `MemorySessionStore` | Process memory with LRU eviction and TTL expiry | Local development, single-process apps, and tests |
| `LitestarStoreSessionStore` | Any Litestar store such as Redis or file storage | Multi-replica deployments sharing session state |

Pass a Litestar store to `LitestarStoreSessionStore` when you run multiple workers:

```python title="shared_sessions.py"
from litestar import Litestar
from litestar.stores.memory import MemoryStore
from litestar_mcp.agent import Agent, AgentChatController, AgentRuntime
from litestar_mcp.agent.sessions import LitestarStoreSessionStore

session_store = LitestarStoreSessionStore(
    store=MemoryStore(),
    ttl_seconds=7200,
    key_prefix="litestar_mcp:session",
)

assistant = Agent(name="assistant", instructions="You are a concise technical assistant.")
app = Litestar(
    route_handlers=[AgentChatController],
    plugins=[AgentRuntime(assistant, sessions=session_store)],
)
```

---

## User Isolation

The runtime partitions every stored session by an owner key derived from the request's authenticated user and tenant. Because the owner key is part of every lookup, one signed-in user cannot read or append to another user's session even by guessing its ID.

Unauthenticated callers use a shared anonymous namespace with server-minted session IDs. If an anonymous caller sends a session ID that does not already exist, the runtime ignores it and mints a fresh ID instead.

---

## Queued Turns

For long-running turns that should survive disconnects or run on separate worker processes, switch to `QueuedAgentChatController` with the `queues` extra. See [Queued Agent Turns](../queues/queued-agent-turns.md) for background worker setup and `Last-Event-ID` SSE replay.

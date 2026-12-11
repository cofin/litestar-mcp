---
title: Queued Agent Turns
---

# Queued Agent Turns

Move multi-step agent turns out of HTTP request handlers so slow model calls and tool loops do not hit reverse-proxy timeouts. `QueuedAgentChatController` accepts a turn immediately with HTTP 202 and streams events over `ChannelsPlugin`.

```python title="queued_agent_turns.py"
--8<-- "docs/examples/snippets/queued_agent_turns.py:example"
```

---

## How Streaming Works

The diagram below shows how web servers enqueue turns, how workers publish sequenced frames, and how clients resume streams after reconnects.

--8<-- "tools/docs/includes/diagram-agent-streaming.html"

---

## Starting a Turn

The queued chat controller mounts at `/agent` and accepts requests at `POST /agent/turns`. Send a JSON body with `user_message` (or `message`), plus optional session, turn, agent name, and dynamic context fields.

Before enqueuing work, the controller captures the authenticated caller's user ID, tenant, roles, and scopes into a snapshot. It schedules the job on the agent queue and returns HTTP 202 right away:

```json
{
  "session_id": "9b1deb4d3b7d4bad9bdd2b0d7b3dcb6d",
  "turn_id": "4f3c2e1a9d8b7c6e5f4a3b2c1d0e9f8a",
  "stream_url": "/agent/turns/4f3c2e1a9d8b7c6e5f4a3b2c1d0e9f8a/stream"
}
```

When a queue worker claims the job, it looks up the named runtime from `AgentRegistry` and restores the caller's tool context. Register your runtimes with `set_agent_registry` and bind channels with `set_channels_service` during worker startup.

Because the runtime uses `LitestarStoreSessionStore` backed by a shared Litestar store, conversation history stays consistent across replicas. As the agent produces thoughts, text deltas, tool calls, and handoffs, the worker stamps each frame with a 1-based sequence number and publishes it through `emit_agent_frame`.

---

## Reconnecting Streams

Connect to `GET /agent/turns/{turn_id}/stream` to receive Server-Sent Events for that turn. Each SSE event sets its ID to the frame sequence number and its event name to the frame type:

```text
id: 1
event: session
data: {"event_type":"session","turn_id":"4f3c...","seq":1,"payload":{"session_id":"9b1d..."}}

id: 2
event: delta
data: {"event_type":"delta","turn_id":"4f3c...","seq":2,"agent_name":"root","text":"Background analysis completed."}

id: 3
event: complete
data: {"event_type":"complete","turn_id":"4f3c...","seq":3,"agent_name":"root","payload":{"output":"Background analysis completed."}}
```

The stream handles late connections and dropped networks automatically:

- **History replay before live events**: If the worker published frames before the client connected, channels replay buffered history up to `replay_limit` (default 1000) before switching to live updates.
- **Cursor resumption**: When a browser or HTTP client reconnects with the `Last-Event-ID` header, the controller skips every frame at or below that sequence number.
- **Keep-alive pings**: While waiting for a slow model response, the controller sends an SSE ping event every `ping_interval` seconds (default 15.0) so proxies keep the connection open.
- **Automatic stream close**: Once a complete or error frame arrives, the controller closes the channel subscription and finishes the HTTP response.

---

## Next Steps

- [Sessions & Streaming](../agents/sessions-and-streaming.md): Learn about session stores, owner isolation, and inline SSE streaming.
- [Production Deployment](../security/deployment.md): Configure Redis channels and external workers for multi-replica deployments.
- [Tasks and Queues Reference](../reference/tasks-and-queues.md): Full API reference for the queued chat controller, turn manager, agent registry, and principal snapshots.

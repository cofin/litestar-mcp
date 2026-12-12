---
title: Production Deployment
---

# Production Deployment

Run your MCP server across multiple web and worker replicas without sticky load-balancer sessions. Replace local memory defaults with shared Redis stores, cross-worker channels, and external queue workers.

| Component | Local Default | Multi-Replica Requirement |
| :--- | :--- | :--- |
| **App stores** | Memory store | Shared Redis store backing tasks, workflows, and `litestar_mcp_sessions` |
| **Agent sessions** | Memory session store | `LitestarStoreSessionStore` in its own dedicated sessions namespace |
| **Live notifications** | Process-local SSE | `ChannelsPlugin` with Redis pub/sub backend |
| **Queue broker** | Ephemeral queue | Durable Redis or SQLSpec backend via `RedisBackendConfig` |
| **Queue workers** | In-process worker | External workers launched with `litestar --app app:app queues run` |
| **Browser origins** | Same-origin only | Explicit `allowed_origins` list for trusted web clients or gateways |

---

## Topology

The diagram below shows how stateless web replicas share storage, channels, and external queue workers behind a load balancer.

--8<-- "tools/docs/includes/diagram-production-deployment.html"

---

## Origin Checks

Web replicas serve stateless 2026-07-28 requests and 2025-11-25 session requests without sticky routing. Session handshakes issue an owner-bound Mcp-Session-Id stored in MCPSessionStore under the litestar_mcp_sessions store (using mcp-session: keys), expiring after `session_ttl_seconds` (default 3600 seconds).

Incoming requests that carry an Origin header are checked against `allowed_origins` to block cross-origin browser abuse. List trusted origins explicitly when browser inspectors or hosted apps call your MCP endpoint through a gateway.

---

## Shared Redis Store

Configure a shared `StoreRegistry` on your Litestar app so any web or worker replica can read tasks, workflows, and MCP sessions:

```python title="shared_stores.py"
from litestar import Litestar
from litestar.stores.redis import RedisStore
from litestar.stores.registry import StoreRegistry

from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.agent import Agent, AgentRuntime
from litestar_mcp.agent.sessions import LitestarStoreSessionStore

root_redis_store = RedisStore.with_client(url="redis://redis.internal:6379/0")
stores = StoreRegistry(default_factory=root_redis_store.with_namespace)

agent = Agent(name="assistant", instructions="Assist the authenticated user.")
runtime = AgentRuntime(
    target=agent,
    sessions=LitestarStoreSessionStore(root_redis_store.with_namespace("sessions")),
)

app = Litestar(
    stores=stores,
    plugins=[
        LitestarMCP(MCPConfig(tasks=True)),
        runtime,
    ],
)
```

The MCP plugin resolves the task store and reserved MCP transport session store automatically from the app registry, and the workflow engine resolves the workflow store. Keep agent conversation transcripts in a separate sessions namespace instead of reusing the transport session store.

---

## Cross-Replica SSE

Configure `ChannelsPlugin` with `RedisChannelsPubSubBackend` so task updates, resource updates, server logs, and queued agent frames fan out across all replicas:

```python title="shared_channels.py"
from litestar.channels import ChannelsPlugin
from litestar.channels.backends.redis import RedisChannelsPubSubBackend

from litestar_mcp import MCPConfig

channels_plugin = ChannelsPlugin(
    backend=RedisChannelsPubSubBackend(url="redis://redis.internal:6379/0", history=1000),
    arbitrary_channels_allowed=True,
)

mcp_config = MCPConfig(
    tasks=True,
    enable_get_sse=True,
    subscription_channels=channels_plugin,
)
```

When publishing events from short-lived worker jobs, the server awaits `wait_published` before teardown so final updates flush to Redis.

For resource updates over GET SSE streams or `subscriptions/listen`, set `subscription_authorizer` on `MCPConfig` to authorize each URI per caller.

### Broker Topic and AsyncAPI Pairing

`SubscriptionManager` fans out internal server-to-server routing envelopes across replicas on `MCP_SUBSCRIPTION_BROKER_CHANNEL` (`"litestar-mcp-subscriptions"`), which can be customized via `broker_channel`. Because that broker channel carries internal routing metadata rather than client-facing messages, keep it separate from public AsyncAPI topics when pairing with `litestar-asyncapi`: pass a dedicated `ChannelsPlugin` instance or configure `arbitrary_channels_allowed=True` without listing the broker channel in `channels=[...]`.

When `litestar-asyncapi` is installed and you opt into schema exposure with `include_in_schema=True` on `MCPConfig` or `A2AConfig`, MCP and A2A SSE handlers attach typed `send` metadata automatically under `opt["asyncapi"]`. Any explicit `route_opt["asyncapi"]` entry supplied on the config takes precedence over the defaults.

---

## Queue Workers

Decouple web servers from background workers with external worker placement and a durable broker such as `RedisBackendConfig`:

```python title="production_queues.py"
from litestar import Litestar
from litestar_queues import QueueConfig, QueuePlugin, WorkerConfig
from litestar_queues.backends.redis import RedisBackendConfig

from litestar_mcp import LitestarMCP, MCPConfig

queue_plugin = QueuePlugin(
    config=QueueConfig(
        queue_backend="redis",
        backend_config=RedisBackendConfig(url="redis://redis.internal:6379/0"),
        worker=WorkerConfig(
            placement="external",
            run_app_lifespan=True,
            queues=("mcp", "workflow", "agent", "heavy"),
            max_concurrency=8,
        ),
    ),
)

app = Litestar(
    plugins=[
        queue_plugin,
        LitestarMCP(MCPConfig(tasks=True)),
    ],
)
```

Keep `WorkerConfig(run_app_lifespan=True)` enabled so external workers run startup hooks and open shared stores and database pools before claiming jobs.

Run stateless web replicas and dedicated queue workers from the same application module:

=== "Web Replicas"

    ```bash
    uvicorn app:app --host 0.0.0.0 --port 8000 --workers 4
    ```

=== "External Queue Workers"

    ```bash
    litestar --app app:app queues run
    ```

---

## Pre-Deploy Checks

Run the built-in readiness validator in CI before rolling out a new image:

```bash
litestar --app app:app mcp validate --require-oauth --strict
```

See [Observability and Readiness Checks](observability.md) for all validation categories and [Local Dev and Testing](../getting-started/dev-and-testing.md) for local inspection and pytest patterns.

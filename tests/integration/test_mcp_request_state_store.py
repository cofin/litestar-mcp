"""Cross-application check against an explicitly configured test Redis."""

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from litestar import Litestar, post
from litestar.di import NamedDependency
from litestar.testing import AsyncTestClient

from litestar_mcp import (
    LitestarMCP,
    MCPConfig,
    MCPInputRequiredResult,
    MCPRequestContext,
    MCPRequestStateConfig,
    RedisRequestStateStore,
)
from tests.unit.conftest import mcp_post_async

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.mark.asyncio
async def test_shared_redis_continuation_has_one_consumer() -> None:
    if not (url := os.environ.get("MCP_REQUEST_STATE_TEST_REDIS_URL")):
        pytest.skip("MCP_REQUEST_STATE_TEST_REDIS_URL is unset")
    redis = pytest.importorskip("redis.asyncio")
    namespace = f"request-state-test-{uuid4()}"
    secret = secrets.token_bytes(32)
    completions = 0

    @post("/exchange", mcp_tool="exchange")
    async def exchange(mcp_context: NamedDependency[MCPRequestContext]) -> "MCPInputRequiredResult | dict[str, str]":
        nonlocal completions
        state = mcp_context.request_state
        if state is None:
            return MCPInputRequiredResult(request_state="issued")
        completions += 1
        return {"status": state}

    def app() -> Litestar:
        client = redis.Redis.from_url(url)

        @asynccontextmanager
        async def redis_lifespan(_: Litestar) -> "AsyncIterator[None]":
            async with client:
                yield

        state_config = MCPRequestStateConfig(
            store=RedisRequestStateStore(client),
            secret=secret,
            namespace=namespace,
            owner_key=lambda _: "redis-test-owner",
        )
        return Litestar(
            route_handlers=[exchange],
            lifespan=[redis_lifespan],
            plugins=[LitestarMCP(MCPConfig(tool_request_state=state_config))],
        )

    async with AsyncTestClient(app()) as client1, AsyncTestClient(app()) as client2:
        params = {"name": "exchange"}
        issued = await mcp_post_async(client1, "tools/call", params)
        params["requestState"] = issued.json()["result"]["requestState"]
        results = await asyncio.gather(
            mcp_post_async(client1, "tools/call", params, msg_id=2),
            mcp_post_async(client2, "tools/call", params, msg_id=3),
        )
        assert completions == 1
        assert sorted(response.status_code for response in results) == [200, 400]

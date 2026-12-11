"""Unit tests for operational resilience MCP JSON-RPC middleware policies."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from litestar.stores.base import Store

from litestar_mcp.core.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    JSONRPCError,
    JSONRPCErrorException,
    JSONRPCMiddleware,
    JSONRPCRequest,
    JSONRPCRouter,
)
from litestar_mcp.mcp import middleware as middleware_mod
from litestar_mcp.mcp._middleware_policies import (
    DEFAULT_CACHEABLE_METHODS,
    DEFAULT_RETRYABLE_METHODS,
    MCP_CACHE_STORE_NAME,
    RateLimitingMiddleware,
    ResponseCachingMiddleware,
    RetryMiddleware,
)
from litestar_mcp.mcp.auth.models import VerifiedToken
from litestar_mcp.mcp.middleware import MCPMiddleware
from litestar_mcp.mcp.service import MCPRequestContext


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _TimedMemoryStore(Store):
    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self._entries: dict[str, tuple[bytes, float | None]] = {}
        self.recorded_ttls: list[int | timedelta | None] = []

    async def set(self, key: str, value: str | bytes, expires_in: int | timedelta | None = None) -> None:
        self.recorded_ttls.append(expires_in)
        raw = value.encode("utf-8") if isinstance(value, str) else value
        if expires_in is None:
            deadline = None
        elif isinstance(expires_in, timedelta):
            deadline = self._clock() + expires_in.total_seconds()
        else:
            deadline = self._clock() + float(expires_in)
        self._entries[key] = (raw, deadline)

    async def get(self, key: str, renew_for: int | timedelta | None = None) -> bytes | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        raw, deadline = entry
        if deadline is not None and self._clock() >= deadline:
            self._entries.pop(key, None)
            return None
        return raw

    async def delete(self, key: str) -> None:
        self._entries.pop(key, None)

    async def delete_all(self) -> None:
        self._entries.clear()

    async def exists(self, key: str) -> bool:
        return (await self.get(key)) is not None

    async def expires_in(self, key: str) -> int | None:
        entry = self._entries.get(key)
        if entry is None or entry[1] is None:
            return None
        remaining = entry[1] - self._clock()
        return max(0, int(remaining))


def _make_context(
    *,
    owner_id: str | None = "user:a",
    client_id: str = "client-1",
    protocol_version: str = "2026-07-28",
    client_capabilities: dict[str, Any] | None = None,
    progress_token: str | int | None = None,
) -> MCPRequestContext:
    return MCPRequestContext(
        client_id=client_id,
        owner_id=owner_id,
        protocol_version=protocol_version,
        client_capabilities=client_capabilities,
        progress_token=progress_token,
    )


@pytest.mark.parametrize(
    ("symbol_name", "expected_obj"),
    [
        ("MCP_CACHE_STORE_NAME", MCP_CACHE_STORE_NAME),
        ("DEFAULT_CACHEABLE_METHODS", DEFAULT_CACHEABLE_METHODS),
        ("DEFAULT_RETRYABLE_METHODS", DEFAULT_RETRYABLE_METHODS),
        ("ResponseCachingMiddleware", ResponseCachingMiddleware),
        ("RateLimitingMiddleware", RateLimitingMiddleware),
        ("RetryMiddleware", RetryMiddleware),
    ],
)
def test_middleware_module_reexports_policy_symbols(symbol_name: str, expected_obj: Any) -> None:
    """litestar_mcp.mcp.middleware re-exports operational policy constants and classes."""
    assert symbol_name in middleware_mod.__all__
    assert symbol_name in dir(middleware_mod)
    assert getattr(middleware_mod, symbol_name) is expected_obj


def test_middleware_module_unknown_attribute_raises_attribute_error() -> None:
    """Accessing an undefined symbol on litestar_mcp.mcp.middleware raises AttributeError."""
    missing_attr = "MissingMiddleware"
    with pytest.raises(AttributeError, match="has no attribute 'MissingMiddleware'"):
        getattr(middleware_mod, missing_attr)


@pytest.mark.parametrize(
    "factory",
    [
        ResponseCachingMiddleware,
        lambda: RateLimitingMiddleware(rate=5.0),
        RetryMiddleware,
    ],
)
def test_policy_middleware_satisfies_protocols(factory: Any) -> None:
    """All three policy middleware classes inherit MCPMiddleware and satisfy JSONRPCMiddleware."""
    instance = factory()
    assert isinstance(instance, MCPMiddleware)
    assert isinstance(instance, JSONRPCMiddleware)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ttl_seconds": 0},
        {"ttl_seconds": -5},
        {"ttl_seconds": True},
        {"cache_scope": "tenant"},
    ],
)
def test_response_caching_middleware_rejects_invalid_config(kwargs: dict[str, Any]) -> None:
    """ResponseCachingMiddleware validates ttl_seconds and cache_scope."""
    with pytest.raises(ValueError):
        ResponseCachingMiddleware(**kwargs)


@pytest.mark.asyncio
async def test_response_caching_hit_rewrites_request_id_and_isolates_mutations() -> None:
    """Cache hits rewrite request.id and return independent decoded copies without re-invoking handler."""
    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"tools": [{"name": "ping", "callCount": calls}]}

    mw = ResponseCachingMiddleware()
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/list", handle_list)
    ctx = _make_context()

    first = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list", params={"b": 2, "a": 1}), ctx
    )
    assert first is not None
    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ping", "callCount": 1}]}}
    first["result"]["tools"].append({"name": "tampered"})

    second = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list", params={"a": 1, "b": 2}), ctx
    )
    assert second == {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "ping", "callCount": 1}]}}
    assert calls == 1


@pytest.mark.asyncio
async def test_response_caching_ttl_expiry_and_bind_store() -> None:
    """bind_store attaches the app store when unset and entries expire after ttl_seconds."""
    clock = _FakeClock()
    store = _TimedMemoryStore(clock)
    explicit_store = _TimedMemoryStore(clock)

    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"count": calls}

    mw = ResponseCachingMiddleware(ttl_seconds=30)
    mw.bind_store(store)
    mw.bind_store(explicit_store)
    assert mw._store is store

    explicit_mw = ResponseCachingMiddleware(store=explicit_store, ttl_seconds=15)
    explicit_mw.bind_store(store)
    assert explicit_mw._store is explicit_store

    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/list", handle_list)
    ctx = _make_context()

    first = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), ctx)
    clock.advance(29.0)
    second = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"), ctx)
    clock.advance(2.0)
    third = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"), ctx)

    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"count": 1}}
    assert second == {"jsonrpc": "2.0", "id": 2, "result": {"count": 1}}
    assert third == {"jsonrpc": "2.0", "id": 3, "result": {"count": 2}}
    assert store.recorded_ttls == [30, 30]


@pytest.mark.asyncio
async def test_response_caching_private_vs_public_owner_isolation() -> None:
    """Private scope isolates entries per owner_id while public scope shares unless cacheScope is private."""
    private_calls: list[str | None] = []

    async def handle_private(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        private_calls.append(ctx.owner_id)
        return {"owner": ctx.owner_id}

    private_router = JSONRPCRouter(middleware=[ResponseCachingMiddleware(cache_scope="private")])
    private_router.register("tools/list", handle_private)

    resp_a1 = await private_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"),
        _make_context(owner_id="user:a"),
    )
    resp_b1 = await private_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"),
        _make_context(owner_id="user:b"),
    )
    resp_anon = await private_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"),
        _make_context(owner_id=None),
    )
    resp_a2 = await private_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=4, method="tools/list"),
        _make_context(owner_id="user:a"),
    )

    assert resp_a1 == {"jsonrpc": "2.0", "id": 1, "result": {"owner": "user:a"}}
    assert resp_b1 == {"jsonrpc": "2.0", "id": 2, "result": {"owner": "user:b"}}
    assert resp_anon == {"jsonrpc": "2.0", "id": 3, "result": {"owner": None}}
    assert resp_a2 == {"jsonrpc": "2.0", "id": 4, "result": {"owner": "user:a"}}
    assert private_calls == ["user:a", "user:b", None]

    public_calls = 0

    async def handle_public(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal public_calls
        public_calls += 1
        if params.get("sensitive"):
            return {"owner": ctx.owner_id, "cacheScope": "private"}
        return {"shared": public_calls}

    public_router = JSONRPCRouter(middleware=[ResponseCachingMiddleware(cache_scope="public")])
    public_router.register("resources/read", handle_public)

    shared_1 = await public_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=10, method="resources/read", params={"uri": "item://1"}),
        _make_context(owner_id="user:a"),
    )
    shared_2 = await public_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=11, method="resources/read", params={"uri": "item://1"}),
        _make_context(owner_id="user:b"),
    )
    assert shared_1 == {"jsonrpc": "2.0", "id": 10, "result": {"shared": 1}}
    assert shared_2 == {"jsonrpc": "2.0", "id": 11, "result": {"shared": 1}}
    assert public_calls == 1

    priv_1 = await public_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=12, method="resources/read", params={"sensitive": True}),
        _make_context(owner_id="user:a"),
    )
    priv_2 = await public_router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=13, method="resources/read", params={"sensitive": True}),
        _make_context(owner_id="user:b"),
    )
    assert priv_1 == {"jsonrpc": "2.0", "id": 12, "result": {"owner": "user:a", "cacheScope": "private"}}
    assert priv_2 == {"jsonrpc": "2.0", "id": 13, "result": {"owner": "user:b", "cacheScope": "private"}}
    assert public_calls == 3


@pytest.mark.asyncio
async def test_response_caching_isolates_ui_mode_and_protocol_version() -> None:
    """Cache keys separate none, no_ui, and ui client capabilities as well as protocol versions."""
    seen: list[tuple[str, dict[str, Any] | None]] = []

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        seen.append((ctx.protocol_version, ctx.ui_capabilities))
        return {"index": len(seen)}

    router = JSONRPCRouter(middleware=[ResponseCachingMiddleware()])
    router.register("tools/list", handle_list)

    r_none = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"),
        _make_context(client_capabilities=None),
    )
    r_no_ui = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"),
        _make_context(client_capabilities={}),
    )
    r_ui = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"),
        _make_context(client_capabilities={"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}}),
    )
    r_old_proto = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=4, method="tools/list"),
        _make_context(protocol_version="2025-11-25", client_capabilities=None),
    )
    r_ui_hit = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=5, method="tools/list"),
        _make_context(client_capabilities={"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}}),
    )

    assert r_none is not None
    assert r_no_ui is not None
    assert r_ui is not None
    assert r_old_proto is not None
    assert r_none["result"] == {"index": 1}
    assert r_no_ui["result"] == {"index": 2}
    assert r_ui["result"] == {"index": 3}
    assert r_old_proto["result"] == {"index": 4}
    assert r_ui_hit == {"jsonrpc": "2.0", "id": 5, "result": {"index": 3}}
    assert len(seen) == 4


@pytest.mark.asyncio
async def test_response_caching_isolates_a2ui_and_ui_modes() -> None:
    """Cache keys isolate none, no_ui, ui-only, a2ui-only, and combined ui+a2ui clients."""
    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"index": calls}

    router = JSONRPCRouter(middleware=[ResponseCachingMiddleware()])
    router.register("tools/list", handle_list)

    r_no_ui = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"),
        _make_context(client_capabilities={}),
    )
    r_a2ui_only = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"),
        MCPRequestContext(
            client_id="c",
            owner_id="user:a",
            client_capabilities={"extensions": {"org.a2ui/client-capabilities": {"supportedCatalogIds": ["v1"]}}},
            a2ui_capabilities={"supportedCatalogIds": ["v1"]},
        ),
    )
    r_ui_only = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"),
        _make_context(client_capabilities={"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}}),
    )
    r_both = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=4, method="tools/list"),
        MCPRequestContext(
            client_id="c",
            owner_id="user:a",
            client_capabilities={
                "extensions": {
                    "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]},
                    "org.a2ui/client-capabilities": {"supportedCatalogIds": ["v1"]},
                }
            },
            a2ui_capabilities={"supportedCatalogIds": ["v1"]},
        ),
    )
    r_a2ui_hit = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=5, method="tools/list"),
        MCPRequestContext(
            client_id="c2",
            owner_id="user:a",
            client_capabilities={"extensions": {"org.a2ui/client-capabilities": {"supportedCatalogIds": ["v1"]}}},
            a2ui_capabilities={"supportedCatalogIds": ["v1"]},
        ),
    )

    assert r_no_ui == {"jsonrpc": "2.0", "id": 1, "result": {"index": 1}}
    assert r_a2ui_only == {"jsonrpc": "2.0", "id": 2, "result": {"index": 2}}
    assert r_ui_only == {"jsonrpc": "2.0", "id": 3, "result": {"index": 3}}
    assert r_both == {"jsonrpc": "2.0", "id": 4, "result": {"index": 4}}
    assert r_a2ui_hit == {"jsonrpc": "2.0", "id": 5, "result": {"index": 2}}
    assert calls == 4


@pytest.mark.asyncio
async def test_response_caching_isolates_oauth_scopes_for_same_owner() -> None:
    """Private cache keys isolate distinct OAuth scopes for the same owner_id and normalize scope order."""
    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    router = JSONRPCRouter(middleware=[ResponseCachingMiddleware(cache_scope="private")])
    router.register("tools/list", handle_list)

    req_read = SimpleNamespace(scope={"auth": VerifiedToken(subject="user:a", scopes=("mcp:read",))})
    req_write = SimpleNamespace(scope={"auth": VerifiedToken(subject="user:a", scopes=("mcp:read", "mcp:write"))})
    req_write_reordered = SimpleNamespace(
        scope={"auth": VerifiedToken(subject="user:a", scopes=("mcp:write", "mcp:read"))}
    )

    resp_read = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"),
        MCPRequestContext(client_id="c", owner_id="user:a", request=cast("Any", req_read)),
    )
    resp_write = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"),
        MCPRequestContext(client_id="c", owner_id="user:a", request=cast("Any", req_write)),
    )
    resp_write_hit = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"),
        MCPRequestContext(client_id="c", owner_id="user:a", request=cast("Any", req_write_reordered)),
    )

    assert resp_read == {"jsonrpc": "2.0", "id": 1, "result": {"call": 1}}
    assert resp_write == {"jsonrpc": "2.0", "id": 2, "result": {"call": 2}}
    assert resp_write_hit == {"jsonrpc": "2.0", "id": 3, "result": {"call": 2}}
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("context_cache_scope", "expected_calls"), [("private", 2), ("public", 1)])
async def test_response_caching_public_middleware_respects_context_cache_scope(
    context_cache_scope: str,
    expected_calls: int,
) -> None:
    """Public ResponseCachingMiddleware skips caching when context.cache_scope is private even before _finalize_result."""
    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"owner": ctx.owner_id, "call": calls}

    router = JSONRPCRouter(middleware=[ResponseCachingMiddleware(cache_scope="public")])
    router.register("tools/list", handle_list)

    ctx_a = _make_context(owner_id="user:a")
    setattr(ctx_a, "cache_scope", context_cache_scope)
    ctx_b = _make_context(owner_id="user:b")
    setattr(ctx_b, "cache_scope", context_cache_scope)

    first = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), ctx_a)
    second = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"), ctx_b)

    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"owner": "user:a", "call": 1}}
    assert second == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"owner": "user:a" if expected_calls == 1 else "user:b", "call": expected_calls},
    }
    assert calls == expected_calls


@pytest.mark.asyncio
async def test_response_caching_invalidate_bumps_epoch() -> None:
    """Calling invalidate() forces the next read to miss and invoke the handler."""
    calls = 0

    async def handle_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"generation": calls}

    mw = ResponseCachingMiddleware()
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/list", handle_list)
    ctx = _make_context()

    first = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), ctx)
    cached = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"), ctx)
    mw.invalidate()
    refreshed = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"), ctx)

    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"generation": 1}}
    assert cached == {"jsonrpc": "2.0", "id": 2, "result": {"generation": 1}}
    assert refreshed == {"jsonrpc": "2.0", "id": 3, "result": {"generation": 2}}
    assert calls == 2


@pytest.mark.asyncio
async def test_response_caching_bypass_conditions_and_unserializable_params() -> None:
    """Errors, progress tokens, notifications, non-cacheable methods, and unserializable params bypass cache."""
    calls = 0

    async def handle_read(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if params.get("fail"):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Not found"))
        return {"call": calls}

    async def handle_call(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"toolCall": calls}

    router = JSONRPCRouter(middleware=[ResponseCachingMiddleware()])
    router.register("resources/read", handle_read)
    router.register("tools/call", handle_call)

    err_1 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=1, method="resources/read", params={"fail": True}),
        _make_context(),
    )
    err_2 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=2, method="resources/read", params={"fail": True}),
        _make_context(),
    )
    assert err_1 is not None
    assert err_2 is not None
    assert "error" in err_1
    assert "error" in err_2
    assert calls == 2

    prog_1 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=3, method="resources/read", params={"uri": "a"}),
        _make_context(progress_token="tok-1"),
    )
    prog_2 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=4, method="resources/read", params={"uri": "a"}),
        _make_context(progress_token="tok-2"),
    )
    assert prog_1 is not None
    assert prog_2 is not None
    assert prog_1["result"] == {"call": 3}
    assert prog_2["result"] == {"call": 4}

    notif_resp = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=None, has_id=False, method="resources/read", params={"uri": "a"}),
        _make_context(),
    )
    assert notif_resp is None
    assert calls == 5

    tool_1 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=5, method="tools/call", params={"name": "go"}),
        _make_context(),
    )
    tool_2 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=6, method="tools/call", params={"name": "go"}),
        _make_context(),
    )
    assert tool_1 is not None
    assert tool_2 is not None
    assert tool_1["result"] == {"toolCall": 6}
    assert tool_2["result"] == {"toolCall": 7}

    unserializable_1 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=7, method="resources/read", params={"raw": object()}),
        _make_context(),
    )
    unserializable_2 = await router.dispatch(
        JSONRPCRequest(jsonrpc="2.0", id=8, method="resources/read", params={"raw": object()}),
        _make_context(),
    )
    assert unserializable_1 is not None
    assert unserializable_2 is not None
    assert unserializable_1["result"] == {"call": 8}
    assert unserializable_2["result"] == {"call": 9}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rate": 0.0},
        {"rate": -1.0},
        {"rate": float("inf")},
        {"rate": float("nan")},
        {"rate": True},
        {"rate": 1.0, "burst": 0},
        {"rate": 1.0, "burst": -2},
        {"rate": 1.0, "burst": True},
    ],
)
def test_rate_limiting_middleware_rejects_invalid_config(kwargs: dict[str, Any]) -> None:
    """RateLimitingMiddleware validates positive finite rate and positive integer burst."""
    with pytest.raises(ValueError):
        RateLimitingMiddleware(**kwargs)


@pytest.mark.asyncio
async def test_rate_limiting_burst_rejection_refill_and_owner_isolation() -> None:
    """RateLimitingMiddleware enforces burst, returns 429 data, isolates owners, and refills with clock."""
    clock = _FakeClock(initial=10.0)
    calls = 0

    async def handle_call(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": calls}

    mw = RateLimitingMiddleware(rate=2.0, burst=2, clock=clock)
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/call", handle_call)

    ctx_a = _make_context(owner_id="user:a")
    ctx_b = _make_context(owner_id="user:b")

    ok_1 = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call"), ctx_a)
    ok_2 = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call"), ctx_a)
    rejected = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/call"), ctx_a)
    other_owner = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=4, method="tools/call"), ctx_b)

    assert ok_1 == {"jsonrpc": "2.0", "id": 1, "result": {"ok": 1}}
    assert ok_2 == {"jsonrpc": "2.0", "id": 2, "result": {"ok": 2}}
    assert rejected == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {
            "code": INTERNAL_ERROR,
            "message": "Rate limit exceeded",
            "data": {"statusCode": 429, "retryAfterSeconds": 0.5},
        },
    }
    assert other_owner == {"jsonrpc": "2.0", "id": 4, "result": {"ok": 3}}

    clock.advance(0.5)
    refilled = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=5, method="tools/call"), ctx_a)
    assert refilled == {"jsonrpc": "2.0", "id": 5, "result": {"ok": 4}}


@pytest.mark.asyncio
async def test_rate_limiting_method_filter_and_bucket_eviction() -> None:
    """RateLimitingMiddleware respects methods filter, custom key_func, and caps stored bucket keys."""
    clock = _FakeClock(initial=0.0)
    calls = 0

    async def handle(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": calls}

    mw = RateLimitingMiddleware(
        rate=10.0,
        burst=1,
        methods=("tools/call",),
        key_func=lambda req, ctx: str(req.params.get("tenant", ctx.owner_id or "anon")),
        clock=clock,
    )
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/list", handle)
    router.register("tools/call", handle)

    list_1 = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), _make_context())
    list_2 = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"), _make_context())
    assert list_1 == {"jsonrpc": "2.0", "id": 1, "result": {"ok": 1}}
    assert list_2 == {"jsonrpc": "2.0", "id": 2, "result": {"ok": 2}}

    await asyncio.gather(
        *(
            router.dispatch(
                JSONRPCRequest(jsonrpc="2.0", id=idx, method="tools/call", params={"tenant": f"t-{idx}"}),
                _make_context(),
            )
            for idx in range(10_005)
        )
    )
    assert len(mw._buckets) <= 10_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner_id", "session_id", "client_host", "expected_bucket_key"),
    [
        ("user:1", "sess-1", "198.51.100.10", "user:1"),
        (None, "sess-1", "198.51.100.10", "sess-1"),
        (None, None, "198.51.100.10", "198.51.100.10"),
        (None, None, None, "anonymous"),
    ],
)
async def test_rate_limiting_default_key_precedence_and_client_id_rotation(
    owner_id: str | None,
    session_id: str | None,
    client_host: str | None,
    expected_bucket_key: str,
) -> None:
    """RateLimitingMiddleware keys on owner_id -> session_id -> request.client.host -> anonymous, ignoring client_id."""
    clock = _FakeClock(initial=10.0)
    calls = 0

    async def handle_call(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": calls}

    mw = RateLimitingMiddleware(rate=1.0, burst=1, clock=clock)
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/call", handle_call)

    fake_request = SimpleNamespace(client=SimpleNamespace(host=client_host)) if client_host is not None else None
    ctx_first = MCPRequestContext(
        client_id="client-a",
        owner_id=owner_id,
        session_id=session_id,
        request=cast("Any", fake_request),
    )
    ctx_rotated = MCPRequestContext(
        client_id="client-b-rotated",
        owner_id=owner_id,
        session_id=session_id,
        request=cast("Any", fake_request),
    )

    first = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call"), ctx_first)
    second = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/call"), ctx_rotated)

    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"ok": 1}}
    assert second is not None
    assert second["error"]["data"]["statusCode"] == 429
    assert list(mw._buckets.keys()) == [expected_bucket_key]
    assert calls == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_retries": -1},
        {"max_retries": True},
        {"base_delay_seconds": -0.1},
        {"base_delay_seconds": float("nan")},
        {"base_delay_seconds": 1.0, "max_delay_seconds": 0.5},
        {"backoff_multiplier": 0.5},
        {"jitter_ratio": -0.1},
        {"jitter_ratio": 1.1},
    ],
)
def test_retry_middleware_rejects_invalid_config(kwargs: dict[str, Any]) -> None:
    """RetryMiddleware validates retry count, backoff, delay bounds, and jitter ratio."""
    with pytest.raises(ValueError):
        RetryMiddleware(**kwargs)


@pytest.mark.asyncio
async def test_retry_middleware_recovery_and_backoff_progression() -> None:
    """RetryMiddleware retries allowlisted methods with exponential backoff and recovers on success."""
    delays: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async def flaky_list(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            msg = "transient timeout"
            raise TimeoutError(msg)
        return {"tools": ["ok"]}

    mw = RetryMiddleware(
        max_retries=2,
        base_delay_seconds=0.1,
        backoff_multiplier=2.0,
        sleep_func=fake_sleep,
    )
    router = JSONRPCRouter(middleware=[mw])
    router.register("tools/list", flaky_list)

    response = await router.dispatch(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), _make_context())
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"tools": ["ok"]}}
    assert attempts == 2
    assert delays == [0.1]


@pytest.mark.asyncio
async def test_retry_middleware_exhaustion_and_max_delay_cap() -> None:
    """RetryMiddleware caps delays at max_delay_seconds and re-raises after exhausting retries."""
    delays: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async def failing_read(params: dict[str, Any], ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        msg = "upstream unreachable"
        raise ConnectionError(msg)

    mw = RetryMiddleware(
        max_retries=3,
        base_delay_seconds=0.1,
        max_delay_seconds=0.25,
        backoff_multiplier=2.0,
        sleep_func=fake_sleep,
    )

    async def direct_next(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        return await failing_read(req.params, ctx)

    with pytest.raises(ConnectionError, match="upstream unreachable"):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="resources/read"), _make_context(), direct_next)

    assert attempts == 4
    assert delays == [0.1, 0.2, 0.25]


@pytest.mark.asyncio
async def test_retry_middleware_skips_tools_call_by_default_and_never_retries_non_retryable() -> None:
    """RetryMiddleware skips tools/call by default and never retries CancelledError or JSONRPCErrorException."""
    delays: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    mw = RetryMiddleware(
        max_retries=3,
        base_delay_seconds=0.1,
        retryable_exceptions=(Exception,),
        sleep_func=fake_sleep,
    )

    async def fail_timeout(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        msg = "timed out"
        raise TimeoutError(msg)

    with pytest.raises(TimeoutError, match="timed out"):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call"), _make_context(), fail_timeout)
    assert attempts == 1
    assert delays == []

    async def fail_cancelled(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list"), _make_context(), fail_cancelled)
    assert attempts == 2
    assert delays == []

    async def fail_jsonrpc(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="bad params"))

    with pytest.raises(JSONRPCErrorException):
        await mw(JSONRPCRequest(jsonrpc="2.0", id=3, method="tools/list"), _make_context(), fail_jsonrpc)
    assert attempts == 3
    assert delays == []


@pytest.mark.asyncio
async def test_retry_middleware_applies_bounded_jitter() -> None:
    """RetryMiddleware adds bounded jitter up to delay * jitter_ratio."""
    delays: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async def flaky(req: JSONRPCRequest, ctx: MCPRequestContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "retry once"
            raise TimeoutError(msg)
        return {"jsonrpc": "2.0", "id": req.id, "result": {"ok": True}}

    mw = RetryMiddleware(
        max_retries=1,
        base_delay_seconds=0.2,
        jitter_ratio=0.5,
        sleep_func=fake_sleep,
    )
    resp = await mw(JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/list"), _make_context(), flaky)
    assert resp == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    assert len(delays) == 1
    assert 0.2 <= delays[0] <= 0.3

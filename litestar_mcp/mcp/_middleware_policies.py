"""Operational resilience middleware policies for MCP JSON-RPC dispatch pipelines."""

import asyncio
import hashlib
import math
import secrets
import time
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

import anyio
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp._compat import create_default_memory_store
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.middleware import MCPMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from litestar.stores.base import Store

    from litestar_mcp.core.jsonrpc import DispatchNext, JSONRPCRequest
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "DEFAULT_CACHEABLE_METHODS",
    "DEFAULT_RETRYABLE_METHODS",
    "MCP_CACHE_STORE_NAME",
    "RateLimitingMiddleware",
    "ResponseCachingMiddleware",
    "RetryMiddleware",
)

MCP_CACHE_STORE_NAME: str = "litestar_mcp_cache"
"""Default Litestar `StoreRegistry` name used by `ResponseCachingMiddleware`."""

DEFAULT_CACHEABLE_METHODS: frozenset[str] = frozenset(
    {
        "server/discover",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "resources/read",
        "prompts/list",
        "skills/list",
        "skills/get",
    }
)
"""Default read-only MCP JSON-RPC methods eligible for response caching."""

DEFAULT_RETRYABLE_METHODS: frozenset[str] = DEFAULT_CACHEABLE_METHODS
"""Default read-only MCP JSON-RPC methods safe to retry on transient failures."""

_MAX_RATE_LIMIT_BUCKETS: int = 10_000


def _extract_auth_scopes(context: "MCPRequestContext") -> "tuple[str, ...]":
    if context.request is None:
        return ()
    scope = getattr(context.request, "scope", None)
    if not isinstance(scope, Mapping):
        return ()
    auth = scope.get("auth")
    if auth is None:
        return ()
    raw_scopes = getattr(auth, "scopes", None)
    if raw_scopes is None or isinstance(raw_scopes, (str, bytes)) or not isinstance(raw_scopes, Iterable):
        return ()
    return tuple(sorted(str(item) for item in raw_scopes))


def _default_rate_limit_key(context: "MCPRequestContext") -> "str":
    if context.owner_id:
        return context.owner_id
    if context.session_id:
        return context.session_id
    if context.request is not None and context.request.client is not None and context.request.client.host:
        return context.request.client.host
    return "anonymous"


class ResponseCachingMiddleware(MCPMiddleware):
    """Litestar `Store`-backed JSON-RPC response cache with owner isolation and epoch invalidation."""

    def __init__(
        self,
        *,
        store: "Store | None" = None,
        ttl_seconds: "int" = 60,
        methods: "Collection[str]" = DEFAULT_CACHEABLE_METHODS,
        cache_scope: "Literal['private', 'public']" = "private",
        key_prefix: "str" = "litestar_mcp:cache",
    ) -> "None":
        """Initialize the response caching middleware.

        Args:
            store: Optional Litestar `Store` instance; resolved lazily or bound via `bind_store`.
            ttl_seconds: Positive cache entry time-to-live in seconds.
            methods: Collection of MCP JSON-RPC method names eligible for caching.
            cache_scope: Isolation mode (`"private"` scopes by `owner_id`, `"public"` shares across callers).
            key_prefix: Prefix applied to SHA-256 cache keys stored in the backend `Store`.
        """
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            msg = "ttl_seconds must be a positive integer"
            raise ValueError(msg)
        if cache_scope not in ("private", "public"):
            msg = "cache_scope must be 'private' or 'public'"  # type: ignore[unreachable]
            raise ValueError(msg)
        self._store: Store | None = store
        self._ttl_seconds = ttl_seconds
        self._methods: frozenset[str] = frozenset(methods)
        self._cache_scope: Literal["private", "public"] = cache_scope
        self._key_prefix = key_prefix
        self._epoch: int = 0
        self._key_encoder = msgspec.json.Encoder(order="sorted")

    def bind_store(self, store: "Store") -> "None":
        """Attach a Litestar `Store` resolved during `LitestarMCP` initialization when none was supplied."""
        if self._store is None:
            self._store = store

    def invalidate(self) -> "None":
        """Bump the cache epoch so subsequent reads bypass prior cached entries without Store key listing."""
        self._epoch += 1

    def _get_store(self) -> "Store":
        if self._store is None:
            self._store = create_default_memory_store()
        return self._store

    def _build_cache_key(self, request: "JSONRPCRequest", context: "MCPRequestContext") -> "str | None":
        owner_scope = (context.owner_id or "__anonymous__") if self._cache_scope == "private" else "__public__"
        auth_scopes = _extract_auth_scopes(context) if self._cache_scope == "private" else ()
        if context.client_capabilities is None:
            ui_mode = "none"
        elif context.ui_capabilities is not None:
            ui_mode = "ui"
        else:
            ui_mode = "no_ui"
        a2ui_mode = "a2ui" if context.a2ui_capabilities is not None else "no_a2ui"
        key_tuple = (
            self._epoch,
            request.method,
            request.params,
            context.protocol_version,
            owner_scope,
            auth_scopes,
            ui_mode,
            a2ui_mode,
        )
        try:
            encoded = self._key_encoder.encode(key_tuple)
        except (TypeError, ValueError, msgspec.MsgspecError):
            return None
        digest = hashlib.sha256(encoded).hexdigest()
        return f"{self._key_prefix}:{digest}"

    def _should_cache_response(
        self,
        response: "dict[str, Any] | None",
        context: "MCPRequestContext | None" = None,
    ) -> "bool":
        if not isinstance(response, dict) or "error" in response:
            return False
        if self._cache_scope == "public":
            result = response.get("result")
            result_scope = result.get("cacheScope") if isinstance(result, dict) else None
            context_scope = getattr(context, "cache_scope", None) if context is not None else None
            if context_scope is None and context is not None:
                context_config = getattr(context, "config", None)
                if context_config is not None:
                    context_scope = getattr(context_config, "cache_scope", None)
            effective_scope = result_scope or context_scope
            if effective_scope == "private":
                return False
        return True

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Serve cached JSON-RPC responses when eligible, or dispatch and store successful results."""
        if request.method not in self._methods or request.is_notification or context.progress_token is not None:
            return await call_next(request, context)

        cache_key = self._build_cache_key(request, context)
        if cache_key is None:
            return await call_next(request, context)

        store = self._get_store()
        raw = await store.get(cache_key)
        if raw is not None:
            try:
                decoded = decode_json(raw)
            except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
                decoded = None
            if isinstance(decoded, dict):
                decoded["id"] = request.id
                return decoded

        response = await call_next(request, context)
        if self._should_cache_response(response, context):
            try:
                encoded = encode_json(response)
            except (SerializationException, msgspec.MsgspecError, TypeError, ValueError):
                return response
            await store.set(cache_key, encoded, expires_in=self._ttl_seconds)
        return response


class RateLimitingMiddleware(MCPMiddleware):
    """Async per-key token-bucket rate limiter for MCP JSON-RPC requests."""

    def __init__(
        self,
        *,
        rate: "float",
        burst: "int | None" = None,
        methods: "Collection[str] | None" = None,
        key_func: "Callable[[JSONRPCRequest, MCPRequestContext], str] | None" = None,
        clock: "Callable[[], float] | None" = None,
    ) -> "None":
        """Initialize the token-bucket rate limiting middleware.

        Args:
            rate: Sustained token refill rate in requests per second (positive and finite).
            burst: Maximum bucket capacity in requests; defaults to `max(1, math.ceil(rate))`.
            methods: Optional allowlist of MCP methods subject to rate limiting; `None` limits all methods.
            key_func: Optional function deriving the rate-limit bucket key from `(request, context)`.
            clock: Optional monotonic clock callable returning elapsed seconds as a `float`.
        """
        if isinstance(rate, bool) or not math.isfinite(rate) or rate <= 0:
            msg = "rate must be a positive finite number"
            raise ValueError(msg)
        resolved_burst = max(1, math.ceil(rate)) if burst is None else burst
        if isinstance(resolved_burst, bool) or not isinstance(resolved_burst, int) or resolved_burst <= 0:
            msg = "burst must be a positive integer"
            raise ValueError(msg)
        self._rate = float(rate)
        self._burst = resolved_burst
        self._methods: frozenset[str] | None = frozenset(methods) if methods is not None else None
        self._key_func = key_func
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = asyncio.Lock()

    def _evict_if_needed(self, now: "float") -> "None":
        if len(self._buckets) < _MAX_RATE_LIMIT_BUCKETS:
            return
        capacity = float(self._burst)
        stale_keys = [
            bucket_key
            for bucket_key, (tokens, last_ts) in self._buckets.items()
            if min(capacity, tokens + max(0.0, now - last_ts) * self._rate) >= capacity
        ]
        for bucket_key in stale_keys:
            del self._buckets[bucket_key]
        while len(self._buckets) >= _MAX_RATE_LIMIT_BUCKETS:
            self._buckets.pop(next(iter(self._buckets)))

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Enforce the per-key token bucket before forwarding `request` to `call_next`."""
        if self._methods is not None and request.method not in self._methods:
            return await call_next(request, context)

        bucket_key = (
            self._key_func(request, context) if self._key_func is not None else _default_rate_limit_key(context)
        )
        async with self._lock:
            now = float(self._clock())
            capacity = float(self._burst)
            existing = self._buckets.pop(bucket_key, None)
            if existing is None:
                self._evict_if_needed(now)
                tokens = capacity
            else:
                prev_tokens, prev_time = existing
                elapsed = max(0.0, now - prev_time)
                tokens = min(capacity, prev_tokens + elapsed * self._rate)

            if tokens < 1.0:
                self._buckets[bucket_key] = (tokens, now)
                retry_after = max(0.0, (1.0 - tokens) / self._rate)
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INTERNAL_ERROR,
                        message="Rate limit exceeded",
                        data={"statusCode": 429, "retryAfterSeconds": round(retry_after, 3)},
                    )
                )

            self._buckets[bucket_key] = (tokens - 1.0, now)

        return await call_next(request, context)


class RetryMiddleware(MCPMiddleware):
    """Retry transient failures for allowlisted MCP JSON-RPC methods with exponential backoff."""

    def __init__(
        self,
        *,
        max_retries: "int" = 2,
        base_delay_seconds: "float" = 0.05,
        max_delay_seconds: "float" = 2.0,
        backoff_multiplier: "float" = 2.0,
        jitter_ratio: "float" = 0.0,
        retryable_exceptions: "tuple[type[Exception], ...]" = (TimeoutError, ConnectionError, OSError),
        retryable_methods: "Collection[str]" = DEFAULT_RETRYABLE_METHODS,
        sleep_func: "Callable[[float], Awaitable[None]] | None" = None,
    ) -> "None":
        """Initialize the exponential-backoff retry middleware.

        Args:
            max_retries: Maximum number of retry attempts after the initial failure.
            base_delay_seconds: Initial delay before the first retry in seconds.
            max_delay_seconds: Upper bound for backoff delay in seconds before jitter.
            backoff_multiplier: Exponential backoff factor applied per retry attempt (`>= 1.0`).
            jitter_ratio: Optional uniform positive jitter ratio (`0.0` to `1.0`) scaled by delay.
            retryable_exceptions: Exception classes considered transient and safe to retry.
            retryable_methods: Allowlisted MCP JSON-RPC methods eligible for retries.
            sleep_func: Optional async sleep callable replacing `anyio.sleep` for deterministic testing.
        """
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            msg = "max_retries must be a non-negative integer"
            raise ValueError(msg)
        if isinstance(base_delay_seconds, bool) or not math.isfinite(base_delay_seconds) or base_delay_seconds < 0:
            msg = "base_delay_seconds must be non-negative and finite"
            raise ValueError(msg)
        if (
            isinstance(max_delay_seconds, bool)
            or not math.isfinite(max_delay_seconds)
            or max_delay_seconds < base_delay_seconds
        ):
            msg = "max_delay_seconds must be finite and >= base_delay_seconds"
            raise ValueError(msg)
        if isinstance(backoff_multiplier, bool) or not math.isfinite(backoff_multiplier) or backoff_multiplier < 1.0:
            msg = "backoff_multiplier must be finite and >= 1.0"
            raise ValueError(msg)
        if isinstance(jitter_ratio, bool) or not math.isfinite(jitter_ratio) or not (0.0 <= jitter_ratio <= 1.0):
            msg = "jitter_ratio must be between 0.0 and 1.0"
            raise ValueError(msg)
        self._max_retries = max_retries
        self._base_delay_seconds = float(base_delay_seconds)
        self._max_delay_seconds = float(max_delay_seconds)
        self._backoff_multiplier = float(backoff_multiplier)
        self._jitter_ratio = float(jitter_ratio)
        self._retryable_exceptions = tuple(retryable_exceptions)
        self._retryable_methods: frozenset[str] = frozenset(retryable_methods)
        self._sleep_func: Callable[[float], Awaitable[None]] = sleep_func if sleep_func is not None else anyio.sleep

    async def on_request(
        self,
        request: "JSONRPCRequest",
        context: "MCPRequestContext",
        call_next: "DispatchNext",
    ) -> "dict[str, Any] | None":
        """Execute `call_next` and retry transient failures for allowlisted methods."""
        if request.method not in self._retryable_methods or self._max_retries == 0:
            return await call_next(request, context)

        attempt = 0
        while True:
            try:
                return await call_next(request, context)
            except (asyncio.CancelledError, JSONRPCErrorException):
                raise
            except self._retryable_exceptions:
                if attempt >= self._max_retries:
                    raise
                delay = min(
                    self._max_delay_seconds,
                    self._base_delay_seconds * (self._backoff_multiplier**attempt),
                )
                if self._jitter_ratio > 0.0 and delay > 0.0:
                    delay += (secrets.randbelow(1_000_001) / 1_000_000.0) * (delay * self._jitter_ratio)
                attempt += 1
                await self._sleep_func(delay)

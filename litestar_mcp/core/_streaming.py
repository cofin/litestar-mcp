"""Private ownership for request producers consumed by native streaming responses."""

import asyncio
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

import anyio
from anyio.lowlevel import checkpoint, checkpoint_if_cancelled
from litestar.enums import ScopeType
from litestar.middleware import ASGIMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from anyio.streams.memory import MemoryObjectSendStream
    from litestar.types import ASGIApp, Receive, Scope, Send

__all__ = (
    "DEFAULT_STREAM_CLEANUP_TIMEOUT",
    "StreamCleanupMiddleware",
    "StreamOwner",
    "add_stream_cleanup",
    "prefetch_stream",
    "start_stream",
    "validate_stream_cleanup_timeout",
)

DEFAULT_STREAM_CLEANUP_TIMEOUT = 5.0
_STREAM_STATE_KEY = "litestar_mcp.stream_state"
_T = TypeVar("_T")
_R = TypeVar("_R")
_logger = logging.getLogger(__name__)


def validate_stream_cleanup_timeout(timeout: "float") -> None:
    """Validate that a stream cleanup timeout is positive and finite."""
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        msg = "stream_cleanup_timeout must be positive and finite"
        raise ValueError(msg)


class StreamOwner(Generic[_T, _R]):
    """Keep a bounded channel and its producer alive until request cleanup finishes."""

    def __init__(self, capacity: "int", cleanup_timeout: "float") -> None:
        self.sender, self.receiver = anyio.create_memory_object_stream[_T](capacity)
        self._cleanup_timeout = cleanup_timeout
        self._task: asyncio.Task[_R] | None = None
        self._deadline: float | None = None
        self._timed_out = False
        self._result_observed = False
        self._exception_logged = False

    def start(self, producer: "Callable[[MemoryObjectSendStream[_T]], Awaitable[_R]]") -> None:
        """Launch the background producer task writing into the bounded channel."""
        self._task = asyncio.create_task(self._run(producer))

    async def _run(self, producer: "Callable[[MemoryObjectSendStream[_T]], Awaitable[_R]]") -> "_R":
        try:
            return await producer(self.sender)
        finally:
            self.sender.close()

    async def result(self) -> "_R":
        """Await and return the producer result while shielding the underlying task."""
        if self._task is None:
            msg = "Stream producer has not started"
            raise RuntimeError(msg)
        self._result_observed = True
        return await asyncio.shield(self._task)

    def _retrieve_exception(self, task: "asyncio.Task[_R]") -> None:
        if (
            not self._exception_logged
            and not task.cancelled()
            and (error := task.exception()) is not None
            and not self._result_observed
        ):
            self._exception_logged = True
            _logger.error("Stream producer failed during cleanup", exc_info=error)

    async def close(self) -> None:
        """Close the channel and drain or cancel the producer within the cleanup deadline."""
        self.receiver.close()
        self.sender.close()
        task = self._task
        if task is None or task is asyncio.current_task():
            return
        if self._deadline is None:
            self._deadline = asyncio.get_running_loop().time() + self._cleanup_timeout
            if not task.done():
                task.cancel()
        cancelled = False
        with anyio.CancelScope(shield=True):
            while not task.done():
                remaining = self._deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    if not self._timed_out:
                        self._timed_out = True
                        _logger.warning("Stream producer cleanup incomplete after %s seconds", self._cleanup_timeout)
                        task.cancel()
                        task.add_done_callback(self._retrieve_exception)
                    break
                try:
                    await asyncio.wait({task}, timeout=remaining)
                except asyncio.CancelledError:
                    cancelled = True
            if task.done():
                self._retrieve_exception(task)
        if cancelled:
            raise asyncio.CancelledError


@dataclass
class _StreamState:
    cancel_scope: "anyio.CancelScope"
    owner: "StreamOwner[Any, Any] | None" = None
    cleanups: "list[Callable[[], Awaitable[None]]]" = field(default_factory=list)


class StreamCleanupMiddleware(ASGIMiddleware):
    """Own request producers even when native SSE is interrupted during send."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: "Scope", receive: "Receive", send: "Send", next_app: "ASGIApp") -> None:
        """Bind a stream state to the ASGI scope and ensure producer cleanup on exit."""
        with anyio.CancelScope() as cancel_scope:
            state = _StreamState(cancel_scope)
            scope_state = cast("dict[str, Any]", scope).setdefault("state", {})
            scope_state[_STREAM_STATE_KEY] = state
            try:
                await next_app(scope, receive, send)
            finally:
                try:
                    if state.owner is not None:
                        await state.owner.close()
                finally:
                    try:
                        if state.cleanups:
                            with anyio.CancelScope(shield=True):
                                for cleanup in reversed(state.cleanups):
                                    try:
                                        await cleanup()
                                    except Exception:
                                        _logger.exception("Stream cleanup callback failed")
                    finally:
                        scope_state.pop(_STREAM_STATE_KEY, None)


def add_stream_cleanup(scope: "Scope", callback: "Callable[[], Awaitable[None]]") -> None:
    """Register an async cleanup callback invoked on ASGI request exit if bound."""
    scope_state = cast("dict[str, Any]", scope).get("state")
    state = scope_state.get(_STREAM_STATE_KEY) if isinstance(scope_state, Mapping) else None
    if isinstance(state, _StreamState):
        state.cleanups.append(callback)


def start_stream(
    scope: "Scope",
    producer: "Callable[[MemoryObjectSendStream[_T]], Awaitable[_R]]",
    *,
    capacity: "int",
    cleanup_timeout: "float",
) -> "StreamOwner[_T, _R]":
    """Create and register a stream owner on the active ASGI request scope."""
    scope_state = cast("dict[str, Any]", scope).get("state")
    if not isinstance(scope_state, Mapping) or _STREAM_STATE_KEY not in scope_state:
        raise KeyError(_STREAM_STATE_KEY)
    state = cast("_StreamState", scope_state[_STREAM_STATE_KEY])
    previous = state.owner
    if previous is not None:
        state.cleanups.append(previous.close)
    owner: StreamOwner[_T, _R] = StreamOwner(capacity, cleanup_timeout)
    state.owner = owner
    owner.start(producer)
    return owner


async def prefetch_stream(scope: "Scope", receive: "Receive", owner: "StreamOwner[_T, Any]") -> "_T":
    """Temporarily own receive until native SSE can take over disconnect detection."""
    scope_state = cast("dict[str, Any]", scope).get("state")
    if not isinstance(scope_state, Mapping) or _STREAM_STATE_KEY not in scope_state:
        raise KeyError(_STREAM_STATE_KEY)
    state = cast("_StreamState", scope_state[_STREAM_STATE_KEY])

    async def watch_disconnect() -> None:
        while True:
            try:
                message = await receive()
            except Exception:
                _logger.exception("ASGI receive failed during stream prefetch")
                state.cancel_scope.cancel()
                return
            if message["type"] == "http.request" and not message.get("body") and not message.get("more_body", False):
                await checkpoint()
                continue
            if message["type"] != "http.disconnect":
                _logger.warning("Unexpected ASGI message during stream prefetch; aborting request")
            state.cancel_scope.cancel()
            return

    watcher = asyncio.create_task(watch_disconnect())
    try:
        try:
            return await owner.receiver.receive()
        except anyio.EndOfStream:
            await owner.result()
            raise
    finally:
        watcher.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(watcher, return_exceptions=True)
        await checkpoint_if_cancelled()

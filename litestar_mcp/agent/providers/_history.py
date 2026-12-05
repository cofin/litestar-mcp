"""Bounded per-message cache of provider wire history fragments."""

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable

    from litestar_mcp.agent.spec import AgentMessage

__all__ = ("WireHistoryMemo",)

_T = TypeVar("_T")


class WireHistoryMemo:
    """Reuse wire fragments for messages that are unchanged between model steps."""

    __slots__ = ("_capacity", "_entries", "_lock")

    def __init__(self, capacity: "int" = 256) -> "None":
        """Initialize the bounded memo cache.

        Args:
            capacity: Maximum number of cached message fragments. Must be at least 1.
        """
        if isinstance(capacity, bool) or capacity < 1:
            msg = "Wire history memo capacity must be at least 1"
            raise ValueError(msg)
        self._capacity = capacity
        self._entries: OrderedDict[tuple[int, Hashable], tuple[AgentMessage, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def fragment(
        self,
        message: "AgentMessage",
        variant: "Hashable",
        build: "Callable[[AgentMessage], _T]",
    ) -> "_T":
        """Return the cached fragment for this message object, building it on a miss.

        Args:
            message: Transcript message. A hit requires this exact object identity.
            variant: Every other input that shapes the serialized fragment.
            build: Builder invoked without holding the lock. Its output is treated as read-only.

        Returns:
            The cached or newly built wire fragment for ``message`` and ``variant``.
        """
        key = (id(message), variant)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] is message:
                self._entries.move_to_end(key)
                cached: _T = entry[1]
                return cached
        built = build(message)
        with self._lock:
            self._entries[key] = (message, built)
            self._entries.move_to_end(key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)
        return built

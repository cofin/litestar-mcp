"""In-process notification subscriptions for MCP Streamable HTTP."""

import asyncio
import contextlib
import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from litestar_mcp.core.serialization import from_json

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

__all__ = (
    "LOG_LEVEL_SEVERITY",
    "MCP_LOG_LEVELS",
    "MCP_SUBSCRIPTION_BROKER_CHANNEL",
    "MCPLogLevel",
    "StreamLimitExceeded",
    "SubscriptionManager",
    "log_level_allows",
    "validate_log_level",
)

MCPLogLevel = Literal["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"]
"""RFC 5424 severity level literals accepted by MCP logging endpoints."""

MCP_LOG_LEVELS: tuple[MCPLogLevel, ...] = (
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
)
"""Ordered tuple of RFC 5424 MCP log levels from lowest to highest severity."""

LOG_LEVEL_SEVERITY: dict[str, int] = {level: index for index, level in enumerate(MCP_LOG_LEVELS)}
"""Mapping from RFC 5424 log level name to numeric severity rank."""

MCP_SUBSCRIPTION_BROKER_CHANNEL: str = "litestar-mcp-subscriptions"
"""Internal Litestar `ChannelsPlugin` broker topic used to fan out MCP subscription envelopes across workers."""

_CLOSED = object()
_BROKER_CHANNEL = MCP_SUBSCRIPTION_BROKER_CHANNEL
_BROKER_RETRY_INITIAL = 0.5
_BROKER_RETRY_MAX = 30.0
_logger = logging.getLogger(__name__)
_METHOD_FILTERS = {
    "notifications/tools/list_changed": "toolsListChanged",
    "notifications/prompts/list_changed": "promptsListChanged",
    "notifications/resources/list_changed": "resourcesListChanged",
    "notifications/skills/list_changed": "skillsListChanged",
}


def validate_log_level(level: "str") -> "MCPLogLevel":
    """Validate and return an RFC 5424 MCP log severity level."""
    if not isinstance(level, str) or level not in LOG_LEVEL_SEVERITY:
        msg = f"Invalid MCP log level: {level!r}"
        raise ValueError(msg)
    return cast("MCPLogLevel", level)


def log_level_allows(message_level: "str", threshold: "str") -> "bool":
    """Return whether `message_level` meets or exceeds the severity `threshold`."""
    validated_message = validate_log_level(message_level)
    validated_threshold = validate_log_level(threshold)
    return LOG_LEVEL_SEVERITY[validated_message] >= LOG_LEVEL_SEVERITY[validated_threshold]


class StreamLimitExceeded(Exception):  # noqa: N818
    """Raised when the configured subscription stream cap is reached."""


@dataclass
class _Subscription:
    stream_id: "str"
    subscription_id: "Any"
    notifications: "dict[str, Any]"
    queue: "asyncio.Queue[dict[str, Any] | object]"
    closed: "bool" = False
    session_id: "str | None" = None
    owner_id: "str | None" = None
    include_subscription_meta: "bool" = True
    send_acknowledgement: "bool" = True
    is_session_stream: "bool" = False
    authorize: "Callable[[str, dict[str, Any]], Awaitable[bool] | bool] | None" = None
    resource_index: "frozenset[str]" = frozenset()
    task_index: "frozenset[str]" = frozenset()


_MAX_SESSION_LOG_LEVELS = 10_000


class SubscriptionManager:
    """Manage filtered SSE notification streams across MCP protocol modes.

    When a Litestar `ChannelsPlugin` is configured via `channels`, cross-worker
    fan-out publishes and consumes internal routing envelopes on `broker_channel`
    (defaulting to `MCP_SUBSCRIPTION_BROKER_CHANNEL`). This broker topic is an
    internal server-to-server transport channel rather than a client-facing
    AsyncAPI channel.
    """

    def __init__(
        self,
        *,
        max_streams: "int" = 10_000,
        queue_capacity: "int" = 256,
        channels: "Any | None" = None,
        authorizer: "Callable[[str | None, str, dict[str, Any]], Awaitable[bool] | bool] | None" = None,
        default_log_level: "str" = "info",
        broker_channel: "str" = MCP_SUBSCRIPTION_BROKER_CHANNEL,
    ) -> "None":
        if isinstance(max_streams, bool) or max_streams <= 0:
            msg = f"max_streams must be a positive integer, got {max_streams!r}"
            raise ValueError(msg)
        if isinstance(queue_capacity, bool) or queue_capacity <= 0:
            msg = f"queue_capacity must be a positive integer, got {queue_capacity!r}"
            raise ValueError(msg)
        if not isinstance(broker_channel, str) or not broker_channel.strip():
            msg = f"broker_channel must be a non-empty string, got {broker_channel!r}"
            raise ValueError(msg)
        self._max_streams = max_streams
        self._queue_capacity = queue_capacity
        self._channels = channels
        self._authorizer = authorizer
        self._broker_channel = broker_channel.strip()
        self._default_log_level: MCPLogLevel = validate_log_level(default_log_level)
        self._session_log_levels: dict[str, MCPLogLevel] = {}
        self._streams: dict[str, _Subscription] = {}
        self._lock = asyncio.Lock()
        self._broker_task: asyncio.Task[None] | None = None
        self._pending_start: bool = False

    @property
    def broker_channel(self) -> "str":
        """Return the internal `ChannelsPlugin` broker topic used for cross-worker fan-out."""
        return self._broker_channel

    @property
    def channels(self) -> "Any | None":
        """Return the configured `ChannelsPlugin` broker instance, if any."""
        return self._channels

    @property
    def active_stream_count(self) -> "int":
        """Return the number of currently registered subscription streams."""
        return len(self._streams)

    def set_channels(self, channels: "Any | None") -> "None":
        """Configure or clear the `ChannelsPlugin` broker used for cross-worker fan-out."""
        self._channels = channels
        if channels is None:
            self._pending_start = False

    def set_default_log_level(self, level: "str") -> "MCPLogLevel":
        """Validate and update the manager's fallback RFC 5424 log severity threshold."""
        validated = validate_log_level(level)
        self._default_log_level = validated
        return validated

    def set_session_log_level(self, session_id: "str", level: "str") -> "MCPLogLevel":
        """Validate and record the active RFC 5424 log severity threshold for `session_id`."""
        validated = validate_log_level(level)
        if session_id:
            self._session_log_levels.pop(session_id, None)
            if len(self._session_log_levels) >= _MAX_SESSION_LOG_LEVELS:
                self._session_log_levels.pop(next(iter(self._session_log_levels)))
            self._session_log_levels[session_id] = validated
        return validated

    def get_session_log_level(
        self,
        session_id: "str | None",
        *,
        default: "str | None" = None,
    ) -> "MCPLogLevel":
        """Return the active log severity threshold for `session_id`, or the fallback level."""
        fallback = validate_log_level(default) if default is not None else self._default_log_level
        if session_id is None:
            return fallback
        return self._session_log_levels.get(session_id, fallback)

    def clear_session_log_level(self, session_id: "str") -> "None":
        """Remove any cached log severity threshold bound to `session_id`."""
        self._session_log_levels.pop(session_id, None)

    def has_session_stream(self, session_id: "str") -> "bool":
        """Return whether at least one active session SSE stream is bound to `session_id`."""
        if not session_id:
            return False
        return any(
            not state.closed and state.is_session_stream and state.session_id == session_id
            for state in self._streams.values()
        )

    def start(self) -> "None":
        """Start cross-worker fan-out when a `ChannelsPlugin` is configured and an event loop is running."""
        if self._channels is None:
            self._pending_start = False
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self._broker_task is None or self._broker_task.done() or self._broker_task.get_loop().is_closed():
                self._pending_start = True
            return
        previous = self._broker_task
        if previous is not None and not previous.done() and previous.get_loop() is loop:
            self._pending_start = False
            return
        if previous is not None:
            self._cancel_foreign_task(previous)
        self._pending_start = False
        self._broker_task = loop.create_task(self._consume_broker())

    async def open(
        self,
        subscription_id: "Any",
        notifications: "dict[str, Any]",
        *,
        owner_id: "str | None" = None,
        authorize: "Callable[[str, dict[str, Any]], Awaitable[bool] | bool] | None" = None,
    ) -> "tuple[str, AsyncGenerator[dict[str, Any], None]]":
        """Open a filtered stream whose first item is its acknowledgement."""
        return await self._register_stream(
            subscription_id=subscription_id,
            raw_notifications=notifications,
            owner_id=owner_id,
            session_id=None,
            include_subscription_meta=True,
            send_acknowledgement=True,
            is_session_stream=False,
            authorize=authorize,
        )

    async def open_session_stream(
        self,
        *,
        session_id: "str | None" = None,
        owner_id: "str | None" = None,
        notifications: "dict[str, Any] | None" = None,
        authorize: "Callable[[str, dict[str, Any]], Awaitable[bool] | bool] | None" = None,
    ) -> "tuple[str, AsyncGenerator[dict[str, Any], None]]":
        """Open a server-initiated session SSE stream without an acknowledgement frame."""
        base: dict[str, Any] = dict.fromkeys(_METHOD_FILTERS.values(), True)
        merged = {**base, **notifications} if notifications is not None else base
        return await self._register_stream(
            subscription_id=None,
            raw_notifications=merged,
            owner_id=owner_id,
            session_id=session_id,
            include_subscription_meta=False,
            send_acknowledgement=False,
            is_session_stream=True,
            authorize=authorize,
        )

    async def _register_stream(
        self,
        *,
        subscription_id: "Any",
        raw_notifications: "dict[str, Any]",
        owner_id: "str | None",
        session_id: "str | None",
        include_subscription_meta: "bool",
        send_acknowledgement: "bool",
        is_session_stream: "bool",
        authorize: "Callable[[str, dict[str, Any]], Awaitable[bool] | bool] | None",
    ) -> "tuple[str, AsyncGenerator[dict[str, Any], None]]":
        async with self._lock:
            if len(self._streams) >= self._max_streams:
                msg = f"Subscription stream limit exceeded (max_streams={self._max_streams})"
                raise StreamLimitExceeded(msg)
            stream_id = str(uuid4())
            accepted = self._normalize_filter(raw_notifications)
            state = _Subscription(
                stream_id=stream_id,
                subscription_id=subscription_id,
                notifications=accepted,
                queue=asyncio.Queue(maxsize=self._queue_capacity),
                session_id=session_id,
                owner_id=owner_id,
                include_subscription_meta=include_subscription_meta,
                send_acknowledgement=send_acknowledgement,
                is_session_stream=is_session_stream,
                authorize=authorize,
                resource_index=frozenset(accepted.get("resourceSubscriptions", ())),
                task_index=frozenset(accepted.get("taskIds", ())),
            )
            self._streams[stream_id] = state
            if send_acknowledgement:
                state.queue.put_nowait(self._acknowledgement(state))

        if self._pending_start:
            self.start()
        return stream_id, self._stream_events(stream_id, state)

    async def add_resource_subscription(self, session_id: "str", uri: "str") -> "None":
        """Subscribe all active streams bound to `session_id` to updates for `uri`."""
        async with self._lock:
            if not session_id or not uri:
                return
            for state in self._streams.values():
                if state.session_id != session_id:
                    continue
                existing = state.notifications.get("resourceSubscriptions", [])
                uris = list(existing) if isinstance(existing, list) else []
                updated = list(dict.fromkeys([*uris, uri]))
                state.notifications["resourceSubscriptions"] = updated
                state.resource_index = frozenset(updated)

    async def remove_resource_subscription(self, session_id: "str", uri: "str") -> "None":
        """Unsubscribe all active streams bound to `session_id` from updates for `uri`."""
        async with self._lock:
            if not session_id or not uri:
                return
            for state in self._streams.values():
                if state.session_id != session_id:
                    continue
                existing = state.notifications.get("resourceSubscriptions")
                if not isinstance(existing, list):
                    continue
                remaining = list(dict.fromkeys(item for item in existing if item != uri))
                if remaining:
                    state.notifications["resourceSubscriptions"] = remaining
                    state.resource_index = frozenset(remaining)
                else:
                    state.notifications.pop("resourceSubscriptions", None)
                    state.resource_index = frozenset()

    async def publish(
        self,
        method: "str",
        params: "dict[str, Any]",
        *,
        owner_id: "str | None" = None,
        session_id: "str | None" = None,
        strict_owner: "bool" = False,
        strict_session: "bool" = False,
    ) -> "None":
        """Publish a notification only to authorized subscriptions whose filter, session, and owner match."""
        if self._channels is not None:
            envelope: dict[str, Any] = {"method": method, "params": params}
            if owner_id is not None:
                envelope["owner_id"] = owner_id
            if session_id is not None:
                envelope["session_id"] = session_id
            if strict_owner:
                envelope["strict_owner"] = True
            if strict_session:
                envelope["strict_session"] = True
            if hasattr(self._channels, "wait_published"):
                await self._channels.wait_published(envelope, channels=self._broker_channel)
            else:
                outcome = self._channels.publish(envelope, channels=self._broker_channel)
                if inspect.isawaitable(outcome):
                    await outcome
            return
        await self._publish_local(
            method,
            params,
            target_owner_id=owner_id,
            session_id=session_id,
            strict_owner=strict_owner,
            strict_session=strict_session,
        )

    async def disconnect(self, stream_id: "str") -> "None":
        """Remove one stream and wake its consumer."""
        async with self._lock:
            state = self._streams.pop(stream_id, None)
        if state is not None:
            self._close(state)

    async def close_session(self, session_id: "str") -> "None":
        """Close and remove all active SSE streams and cached log thresholds bound to `session_id`."""
        async with self._lock:
            self._session_log_levels.pop(session_id, None)
            matching_ids = [stream_id for stream_id, state in self._streams.items() if state.session_id == session_id]
            states = [self._streams.pop(stream_id) for stream_id in matching_ids]
        for state in states:
            self._close(state)

    async def close_all(self) -> "None":
        """Gracefully close every active stream."""
        self._pending_start = False
        if self._broker_task is not None:
            task = self._broker_task
            self._broker_task = None
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            else:
                self._cancel_foreign_task(task)
        async with self._lock:
            states = tuple(self._streams.values())
            self._streams.clear()
            self._session_log_levels.clear()
        for state in states:
            if state.send_acknowledgement:
                self._complete(state)
            else:
                self._close(state)

    async def _stream_events(
        self,
        stream_id: "str",
        state: "_Subscription",
    ) -> "AsyncGenerator[dict[str, Any], None]":
        try:
            while True:
                if state.closed and state.queue.empty():
                    return
                message = await state.queue.get()
                if message is _CLOSED or not isinstance(message, dict):
                    return
                yield message
        finally:
            await self.disconnect(stream_id)

    async def _publish_local(
        self,
        method: "str",
        params: "dict[str, Any]",
        *,
        target_owner_id: "str | None" = None,
        session_id: "str | None" = None,
        strict_owner: "bool" = False,
        strict_session: "bool" = False,
    ) -> "None":
        async with self._lock:
            states = tuple(self._streams.values())
        for state in states:
            if state.closed:
                continue
            if strict_owner:
                if state.owner_id != target_owner_id:
                    continue
            elif target_owner_id is not None and state.owner_id != target_owner_id:
                continue
            if not self._matches_stream(
                state,
                method,
                params,
                target_session_id=session_id,
                strict_session=strict_session,
            ):
                continue
            if not await self._is_authorized(state, method, params):
                continue
            if state.closed or not self._matches_stream(
                state,
                method,
                params,
                target_session_id=session_id,
                strict_session=strict_session,
            ):
                continue
            tagged_params = self._format_params(state, params)
            try:
                state.queue.put_nowait({"jsonrpc": "2.0", "method": method, "params": tagged_params})
            except asyncio.QueueFull:
                async with self._lock:
                    self._streams.pop(state.stream_id, None)
                _logger.warning("Closing slow MCP subscriber %s after queue overflow", state.stream_id)
                if state.send_acknowledgement:
                    self._complete(state)
                else:
                    self._close(state)

    def _matches_stream(
        self,
        state: "_Subscription",
        method: "str",
        params: "dict[str, Any]",
        *,
        target_session_id: "str | None" = None,
        strict_session: "bool" = False,
    ) -> "bool":
        if method == "notifications/progress":
            return bool(
                state.is_session_stream and target_session_id is not None and state.session_id == target_session_id
            )
        if method == "notifications/message":
            return self._matches_log_stream(
                state,
                params,
                target_session_id=target_session_id,
                strict_session=strict_session,
            )
        if strict_session and state.is_session_stream:
            if target_session_id is None or state.session_id != target_session_id:
                return False
        elif target_session_id is not None and state.session_id != target_session_id:
            return False
        return self._matches_state(state, method, params)

    def _matches_log_stream(
        self,
        state: "_Subscription",
        params: "dict[str, Any]",
        *,
        target_session_id: "str | None" = None,
        strict_session: "bool" = False,
    ) -> "bool":
        msg_level = params.get("level")
        if not isinstance(msg_level, str) or msg_level not in LOG_LEVEL_SEVERITY:
            return False
        if state.is_session_stream:
            session_mismatch = (strict_session and target_session_id is None) or (
                target_session_id is not None and state.session_id != target_session_id
            )
            if session_mismatch:
                return False
            return log_level_allows(msg_level, self.get_session_log_level(state.session_id))
        threshold = state.notifications.get("logLevel")
        if target_session_id is not None or not isinstance(threshold, str) or threshold not in LOG_LEVEL_SEVERITY:
            return False
        return log_level_allows(msg_level, threshold)

    async def _is_authorized(self, state: "_Subscription", method: "str", params: "dict[str, Any]") -> "bool":
        if state.authorize is not None:
            try:
                outcome = state.authorize(method, dict(params))
                allowed = bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
            except Exception:  # noqa: BLE001
                _logger.warning("MCP stream authorization predicate failed for %s; denying delivery", state.stream_id)
                return False
            if not allowed:
                return False
        if self._authorizer is not None:
            try:
                outcome = self._authorizer(state.owner_id, method, dict(params))
                allowed = bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
            except Exception:  # noqa: BLE001
                _logger.warning("MCP subscription manager authorizer failed for %s; denying delivery", state.stream_id)
                return False
            if not allowed:
                return False
        return True

    @staticmethod
    def _format_params(state: "_Subscription", params: "dict[str, Any]") -> "dict[str, Any]":
        tagged_params = dict(params)
        raw_meta = tagged_params.get("_meta")
        if state.include_subscription_meta:
            meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            meta["io.modelcontextprotocol/subscriptionId"] = state.subscription_id
            tagged_params["_meta"] = meta
            return tagged_params
        if isinstance(raw_meta, dict):
            cleaned_meta = {
                key: value for key, value in raw_meta.items() if key != "io.modelcontextprotocol/subscriptionId"
            }
            if cleaned_meta:
                tagged_params["_meta"] = cleaned_meta
            else:
                tagged_params.pop("_meta", None)
        return tagged_params

    @classmethod
    def _complete(cls, state: "_Subscription") -> "None":
        """End a stream with its terminal response, dropping undelivered notifications if the queue is full."""
        state.closed = True
        try:
            state.queue.put_nowait(cls._completion(state))
        except asyncio.QueueFull:
            while not state.queue.empty():
                state.queue.get_nowait()
            state.queue.put_nowait(cls._completion(state))
        cls._close(state)

    @staticmethod
    def _close(state: "_Subscription") -> "None":
        state.closed = True
        with contextlib.suppress(asyncio.QueueFull):
            state.queue.put_nowait(_CLOSED)

    @staticmethod
    def _cancel_foreign_task(task: "asyncio.Task[None]") -> "None":
        task_loop = task.get_loop()
        if not task.done() and not task_loop.is_closed():
            with contextlib.suppress(RuntimeError):
                task_loop.call_soon_threadsafe(task.cancel)

    async def _consume_broker(self) -> "None":
        delay = _BROKER_RETRY_INITIAL
        while True:
            channels = self._channels
            if channels is None:
                return
            try:
                async with channels.start_subscription(self._broker_channel) as subscriber:
                    async for event in subscriber.iter_events():
                        delay = _BROKER_RETRY_INITIAL
                        await self._publish_broker_event(event)
            except Exception:
                _logger.exception("MCP subscription broker failed; resubscribing in %.1fs", delay)
            else:
                _logger.warning("MCP subscription broker stream ended; resubscribing in %.1fs", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _BROKER_RETRY_MAX)

    async def _publish_broker_event(self, event: "Any") -> "None":
        try:
            payload = from_json(event)
        except Exception:  # noqa: BLE001
            _logger.warning("Ignoring undecodable MCP subscription broker event")
            return
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("method"), str)
            or not isinstance(payload.get("params"), dict)
        ):
            return
        raw_owner = payload.get("owner_id")
        raw_session = payload.get("session_id")
        raw_strict_owner = payload.get("strict_owner", False)
        raw_strict_session = payload.get("strict_session", False)
        invalid_scope = (
            (raw_owner is not None and not isinstance(raw_owner, str))
            or (raw_session is not None and not isinstance(raw_session, str))
            or not isinstance(raw_strict_owner, bool)
            or not isinstance(raw_strict_session, bool)
        )
        if invalid_scope:
            _logger.warning("Ignoring MCP subscription broker event with invalid routing scope metadata")
            return
        await self._publish_local(
            payload["method"],
            payload["params"],
            target_owner_id=raw_owner,
            session_id=raw_session,
            strict_owner=raw_strict_owner,
            strict_session=raw_strict_session,
        )

    def _normalize_filter(self, notifications: "dict[str, Any]") -> "dict[str, Any]":
        accepted: dict[str, Any] = {}
        for filter_name in tuple(_METHOD_FILTERS.values()):
            if notifications.get(filter_name) is True:
                accepted[filter_name] = True
        resources = notifications.get("resourceSubscriptions")
        if isinstance(resources, list) and all(isinstance(uri, str) for uri in resources):
            accepted["resourceSubscriptions"] = list(dict.fromkeys(resources))
        tasks = notifications.get("taskIds")
        if isinstance(tasks, list) and all(isinstance(task_id, str) for task_id in tasks):
            accepted["taskIds"] = list(dict.fromkeys(tasks))
        if "logging" in notifications:
            resolved_logging = self._resolve_logging_filter(notifications["logging"], self._default_log_level)
            if resolved_logging is not None:
                accepted["logLevel"] = resolved_logging
        if "logLevel" in notifications:
            accepted["logLevel"] = validate_log_level(notifications["logLevel"])
        return accepted

    @staticmethod
    def _resolve_logging_filter(raw_logging: "Any", default_level: "MCPLogLevel") -> "MCPLogLevel | None":
        if raw_logging is False:
            return None
        if raw_logging is True:
            return default_level
        if isinstance(raw_logging, dict):
            if not raw_logging:
                return default_level
            if "level" in raw_logging:
                return validate_log_level(raw_logging["level"])
            msg = f"Invalid logging subscription filter: {raw_logging!r}"
            raise ValueError(msg)
        msg = f"Invalid logging subscription filter: {raw_logging!r}"
        raise ValueError(msg)

    @staticmethod
    def _acknowledgement(state: "_Subscription") -> "dict[str, Any]":
        return {
            "jsonrpc": "2.0",
            "method": "notifications/subscriptions/acknowledged",
            "params": {
                "_meta": {"io.modelcontextprotocol/subscriptionId": state.subscription_id},
                "notifications": state.notifications,
            },
        }

    @staticmethod
    def _completion(state: "_Subscription") -> "dict[str, Any]":
        return {
            "jsonrpc": "2.0",
            "id": state.subscription_id,
            "result": {
                "resultType": "complete",
                "_meta": {"io.modelcontextprotocol/subscriptionId": state.subscription_id},
            },
        }

    @staticmethod
    def _matches_state(state: "_Subscription", method: "str", params: "dict[str, Any]") -> "bool":
        filter_name = _METHOD_FILTERS.get(method)
        if filter_name is not None:
            return state.notifications.get(filter_name) is True
        if method == "notifications/resources/updated":
            uri = params.get("uri")
            return isinstance(uri, str) and uri in state.resource_index
        if method == "notifications/tasks":
            task_id = params.get("taskId")
            return isinstance(task_id, str) and task_id in state.task_index
        return False

    @staticmethod
    def _matches(notifications: "dict[str, Any]", method: "str", params: "dict[str, Any]") -> "bool":
        filter_name = _METHOD_FILTERS.get(method)
        if filter_name is not None:
            return notifications.get(filter_name) is True
        if method == "notifications/resources/updated":
            return params.get("uri") in notifications.get("resourceSubscriptions", ())
        if method == "notifications/tasks":
            return params.get("taskId") in notifications.get("taskIds", ())
        return False

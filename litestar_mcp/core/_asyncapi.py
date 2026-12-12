"""Optional AsyncAPI SSE metadata builders for MCP and A2A streaming endpoints."""

from typing import TYPE_CHECKING, Any, Literal, TypedDict

from litestar_mcp.core import _typing

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = (
    "A2AAsyncAPIKind",
    "MCPAsyncAPIKind",
    "build_a2a_sse_metadata",
    "build_mcp_sse_metadata",
)

MCPAsyncAPIKind = Literal["session", "subscription"]
"""Supported MCP SSE endpoint kinds for AsyncAPI metadata generation."""

A2AAsyncAPIKind = Literal["jsonrpc", "message_stream", "task_subscribe"]
"""Supported A2A SSE endpoint kinds for AsyncAPI metadata generation."""

_SSE_CONTENT_TYPE = "text/event-stream"


class _MCPNotificationPayload(TypedDict, total=False):
    jsonrpc: str
    method: str
    params: dict[str, Any]


class _MCPSubscriptionAckPayload(TypedDict, total=False):
    jsonrpc: str
    method: Literal["notifications/subscriptions/acknowledged"]
    params: dict[str, Any]


class _MCPSubscriptionCompletePayload(TypedDict, total=False):
    jsonrpc: str
    id: str | int
    result: dict[str, Any]


class _A2AJsonRpcStreamPayload(TypedDict, total=False):
    jsonrpc: str
    id: str | int | float | None
    result: dict[str, Any]


class _A2AJsonRpcErrorPayload(TypedDict, total=False):
    jsonrpc: str
    id: str | int | float | None
    error: dict[str, Any]


class _A2ARestStreamPayload(TypedDict, total=False):
    task: dict[str, Any]
    message: dict[str, Any]
    statusUpdate: dict[str, Any]
    artifactUpdate: dict[str, Any]


class _A2ARestErrorPayload(TypedDict, total=False):
    error: dict[str, Any]


_MessageSpec = tuple[str, str, str, str, Any]
_OperationSpec = tuple[str, str, str, tuple[_MessageSpec, ...]]

_MCP_SSE_SPECS: dict[str, _OperationSpec] = {
    "session": (
        "MCP Session Notification Stream",
        "Stream server-initiated MCP notifications over SSE",
        ("Server-Sent Events stream delivering MCP JSON-RPC 2.0 notifications for an active Streamable HTTP session."),
        (
            (
                "mcp_notification",
                "MCP Notification",
                "JSON-RPC 2.0 MCP notification frame",
                (
                    "Server-initiated JSON-RPC 2.0 notification covering list-changed, "
                    "resource-updated, task, progress, and logging events."
                ),
                _MCPNotificationPayload,
            ),
        ),
    ),
    "subscription": (
        "MCP JSON-RPC Subscription & Progress Stream",
        "Stream MCP subscription and progress frames over SSE",
        ("Server-Sent Events stream opened by `subscriptions/listen` or progress-enabled MCP JSON-RPC requests."),
        (
            (
                "mcp_subscription_acknowledged",
                "MCP Subscription Acknowledged",
                "Subscription acknowledgement frame",
                "Initial `notifications/subscriptions/acknowledged` frame echoing accepted subscription filters.",
                _MCPSubscriptionAckPayload,
            ),
            (
                "mcp_notification",
                "MCP Notification",
                "Filtered JSON-RPC 2.0 MCP notification frame",
                "JSON-RPC 2.0 notification frame emitted over a `subscriptions/listen` or progress SSE response.",
                _MCPNotificationPayload,
            ),
            (
                "mcp_subscription_complete",
                "MCP Subscription Complete",
                "Terminal JSON-RPC 2.0 completion frame",
                "Final JSON-RPC 2.0 response frame sent when a subscription or progress stream closes.",
                _MCPSubscriptionCompletePayload,
            ),
        ),
    ),
}

_A2A_SSE_SPECS: dict[str, _OperationSpec] = {
    "jsonrpc": (
        "A2A JSON-RPC Event Stream",
        "Stream A2A 1.0 task and message events over JSON-RPC SSE",
        ("Server-Sent Events stream produced by A2A JSON-RPC `SendStreamingMessage` and `SubscribeToTask` operations."),
        (
            (
                "a2a_jsonrpc_stream_response",
                "A2A JSON-RPC Stream Response",
                "JSON-RPC 2.0 wrapped A2A StreamResponse event",
                (
                    "JSON-RPC 2.0 result envelope carrying an A2A 1.0 StreamResponse "
                    "(task, message, statusUpdate, or artifactUpdate)."
                ),
                _A2AJsonRpcStreamPayload,
            ),
            (
                "a2a_jsonrpc_stream_error",
                "A2A JSON-RPC Stream Error",
                "JSON-RPC 2.0 error event emitted on stream failure",
                "SSE `error` event carrying a JSON-RPC 2.0 error response payload.",
                _A2AJsonRpcErrorPayload,
            ),
        ),
    ),
    "message_stream": (
        "A2A HTTP+JSON Message Stream",
        "Stream A2A 1.0 message and task updates over HTTP+JSON SSE",
        "Server-Sent Events stream produced by the A2A 1.0 HTTP+JSON `POST /message:stream` route.",
        (
            (
                "a2a_rest_stream_response",
                "A2A HTTP+JSON StreamResponse",
                "A2A 1.0 HTTP+JSON StreamResponse event",
                "Direct A2A 1.0 StreamResponse JSON object emitted on `POST /message:stream`.",
                _A2ARestStreamPayload,
            ),
            (
                "a2a_rest_stream_error",
                "A2A HTTP+JSON Stream Error",
                "A2A 1.0 HTTP+JSON error payload emitted on stream failure",
                "SSE `error` event carrying an A2A 1.0 REST error object.",
                _A2ARestErrorPayload,
            ),
        ),
    ),
    "task_subscribe": (
        "A2A HTTP+JSON Task Subscription Stream",
        "Stream A2A 1.0 task lifecycle updates over HTTP+JSON SSE",
        "Server-Sent Events stream produced by A2A 1.0 HTTP+JSON `:subscribe` task endpoints.",
        (
            (
                "a2a_task_stream_response",
                "A2A Task Subscription StreamResponse",
                "A2A 1.0 HTTP+JSON task subscription event",
                "Direct A2A 1.0 StreamResponse JSON object emitted on `:subscribe` task routes.",
                _A2ARestStreamPayload,
            ),
            (
                "a2a_task_stream_error",
                "A2A Task Subscription Error",
                "A2A 1.0 HTTP+JSON error payload emitted on task subscription failure",
                "SSE `error` event carrying an A2A 1.0 REST error object.",
                _A2ARestErrorPayload,
            ),
        ),
    ),
}


def build_mcp_sse_metadata(kind: "MCPAsyncAPIKind") -> "Any | None":
    """Build AsyncAPI SSE metadata for an MCP endpoint, or `None` when `litestar-asyncapi` is absent.

    Args:
        kind: Either `"session"` (GET session SSE stream) or `"subscription"` (POST subscription/progress stream).

    Returns:
        An `AsyncAPIMetadata` instance describing the SSE `send` operation, or `None`.

    Raises:
        ValueError: If `kind` is not `"session"` or `"subscription"`.
    """
    return _build_sse_metadata(_MCP_SSE_SPECS, kind, label="MCP")


def build_a2a_sse_metadata(kind: "A2AAsyncAPIKind") -> "Any | None":
    """Build AsyncAPI SSE metadata for an A2A streaming endpoint, or `None` when `litestar-asyncapi` is absent.

    Args:
        kind: One of `"jsonrpc"`, `"message_stream"`, or `"task_subscribe"`.

    Returns:
        An `AsyncAPIMetadata` instance describing the SSE `send` operation, or `None`.

    Raises:
        ValueError: If `kind` is not one of the supported A2A streaming kinds.
    """
    return _build_sse_metadata(_A2A_SSE_SPECS, kind, label="A2A")


def _build_sse_metadata(
    specs: "Mapping[str, _OperationSpec]",
    kind: "str",
    *,
    label: "str",
) -> "Any | None":
    spec = specs.get(kind)
    if spec is None:
        msg = f"Unsupported {label} AsyncAPI metadata kind: {kind!r}"
        raise ValueError(msg)
    if not _typing.ASYNCAPI_INSTALLED:
        return None
    title, summary, description, message_specs = spec
    messages = [
        _typing.AsyncAPIMessageDefinition(
            name=msg_name,
            title=msg_title,
            summary=msg_summary,
            description=msg_description,
            payload=msg_payload,
            content_type=_SSE_CONTENT_TYPE,
        )
        for msg_name, msg_title, msg_summary, msg_description, msg_payload in message_specs
    ]
    operation = _typing.AsyncAPIOperationDefinition(
        action="send",
        operation_id=None,
        title=title,
        summary=summary,
        description=description,
        messages=messages,
    )
    return _typing.AsyncAPIMetadata(operations={operation.action: operation})

"""Unit tests for bidirectional ACPConnection JSON-RPC 2.0 framing."""

from collections.abc import Callable
from typing import Any

import anyio
import pytest
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from litestar_mcp.acp.connection import ACPConnection
from litestar_mcp.acp.models import (
    ACP_REQUEST_CANCELLED,
    ACP_RESOURCE_NOT_FOUND,
    ACPError,
    SessionUpdateNotification,
)
from litestar_mcp.core.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
)
from litestar_mcp.core.serialization import decode_json, encode_json


class InMemoryACPTransport:
    """In-memory full-duplex ACPTransport backed by AnyIO memory streams."""

    def __init__(
        self,
        inbound: MemoryObjectReceiveStream[bytes | str | None],
        outbound: MemoryObjectSendStream[bytes],
    ) -> None:
        self._inbound = inbound
        self._outbound = outbound
        self.closed = False

    async def receive_message(self) -> bytes | str | None:
        try:
            return await self._inbound.receive()
        except anyio.EndOfStream:
            return None

    async def send_message(self, payload: bytes) -> None:
        await self._outbound.send(payload)

    async def close(self) -> None:
        self.closed = True
        await self._inbound.aclose()
        await self._outbound.aclose()


def make_transport_pair() -> tuple[
    InMemoryACPTransport,
    MemoryObjectSendStream[bytes | str | None],
    MemoryObjectReceiveStream[bytes],
]:
    """Create a paired server transport and client send/receive channels."""
    c2s_send, c2s_recv = anyio.create_memory_object_stream[bytes | str | None](32)
    s2c_send, s2c_recv = anyio.create_memory_object_stream[bytes](32)
    return InMemoryACPTransport(c2s_recv, s2c_send), c2s_send, s2c_recv


def make_duplex_connections(
    *,
    server_on_request: Callable[[str, dict[str, Any], ACPConnection], Any] | None = None,
    server_on_notification: Callable[[str, dict[str, Any], ACPConnection], Any] | None = None,
    client_request_timeout: float = 60.0,
) -> tuple[ACPConnection, ACPConnection]:
    """Create a pair of bidirectionally wired in-memory `(client_conn, server_conn)` connections."""
    c2s_send, c2s_recv = anyio.create_memory_object_stream[bytes | str | None](64)
    s2c_send, s2c_recv = anyio.create_memory_object_stream[bytes | str | None](64)
    client_transport = InMemoryACPTransport(s2c_recv, c2s_send)
    server_transport = InMemoryACPTransport(c2s_recv, s2c_send)
    client_conn = ACPConnection(client_transport, request_timeout=client_request_timeout)
    server_conn = ACPConnection(
        server_transport,
        on_request=server_on_request,
        on_notification=server_on_notification,
    )
    return client_conn, server_conn


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw_frame", "expected_code"),
    [
        (b'[{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]', INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": null, "method": "initialize"}', INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": true, "method": "initialize"}', INVALID_REQUEST),
        (b'{"jsonrpc": "1.0", "id": 1, "method": "initialize"}', INVALID_REQUEST),
        (b'"just a string"', INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": 1}', INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": 1, "method": 123}', INVALID_REQUEST),
        (b"{malformed json", PARSE_ERROR),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1, 2]}', INVALID_PARAMS),
    ],
)
async def test_acp_connection_rejects_invalid_frames(raw_frame: bytes, expected_code: int) -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport)

    await c2s_send.send(raw_frame)
    await c2s_send.aclose()
    await conn.run()

    response = decode_json(await s2c_recv.receive())
    assert response["jsonrpc"] == "2.0"
    assert response["error"]["code"] == expected_code


@pytest.mark.anyio
@pytest.mark.parametrize("use_str", [False, True])
async def test_acp_connection_rejects_oversized_payload_before_decode(use_str: bool) -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, max_message_bytes=32)

    oversized_bytes = b"{not-even-valid-json-" + (b"x" * 64)
    raw: bytes | str = oversized_bytes.decode("utf-8") if use_str else oversized_bytes

    await c2s_send.send(raw)
    await c2s_send.aclose()
    await conn.run()

    response = decode_json(await s2c_recv.receive())
    assert response["jsonrpc"] == "2.0"
    assert response["id"] is None
    assert response["error"]["code"] == INVALID_REQUEST
    assert response["error"]["message"] == "Message exceeds maximum allowed size"


@pytest.mark.anyio
async def test_acp_connection_full_duplex_round_trip() -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    received_notifications: list[tuple[str, dict[str, Any]]] = []
    notification_arrived = anyio.Event()

    async def on_request(method: str, params: dict[str, Any], connection: ACPConnection) -> dict[str, Any]:
        assert method == "session/prompt"
        file_result = await connection.send_request("fs/read_text_file", {"path": params["path"]})
        await notification_arrived.wait()
        return {"stopReason": "end_turn", "content": file_result["content"]}

    async def on_notification(method: str, params: dict[str, Any], connection: ACPConnection) -> None:
        received_notifications.append((method, params))
        notification_arrived.set()

    conn = ACPConnection(transport, on_request=on_request, on_notification=on_notification)

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)

        await c2s_send.send(
            encode_json({"jsonrpc": "2.0", "id": 1, "method": "session/prompt", "params": {"path": "README.md"}})
        )

        outbound_req = decode_json(await s2c_recv.receive())
        assert outbound_req["method"] == "fs/read_text_file"
        assert outbound_req["params"] == {"path": "README.md"}
        outbound_id = outbound_req["id"]

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "method": "session/ping", "params": {"seq": 1}}))
        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": outbound_id, "result": {"content": "hello world"}}))

        prompt_resp = decode_json(await s2c_recv.receive())
        assert prompt_resp == {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"stopReason": "end_turn", "content": "hello world"},
        }
        assert received_notifications == [("session/ping", {"seq": 1})]
        assert conn.pending_count == 0

        await c2s_send.aclose()


@pytest.mark.anyio
async def test_acp_connection_send_request_timeout_and_cleanup() -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, request_timeout=0.05)

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)

        with pytest.raises(TimeoutError):
            await conn.send_request("fs/read_text_file", {"path": "slow.txt"})

        assert conn.pending_count == 0
        sent = decode_json(await s2c_recv.receive())
        assert sent["method"] == "fs/read_text_file"

        await c2s_send.aclose()


@pytest.mark.anyio
async def test_acp_connection_max_pending_requests_enforced() -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, max_pending_requests=1, request_timeout=5.0)
    first_started = anyio.Event()
    first_result: dict[str, Any] = {}

    async def first_caller() -> None:
        first_started.set()
        first_result["value"] = await conn.send_request("fs/read_text_file", {"path": "a.txt"})

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)
        tg.start_soon(first_caller)
        await first_started.wait()

        first_msg = decode_json(await s2c_recv.receive())
        assert conn.pending_count == 1

        with pytest.raises(ACPError) as exc_info:
            await conn.send_request("fs/read_text_file", {"path": "b.txt"})
        assert exc_info.value.code == INTERNAL_ERROR

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": first_msg["id"], "result": {"ok": True}}))
        await c2s_send.aclose()

    assert first_result["value"] == {"ok": True}
    assert conn.pending_count == 0


@pytest.mark.anyio
async def test_acp_connection_eof_fails_inflight_outbound_requests() -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, request_timeout=5.0)
    captured_error: list[ACPError] = []

    async def caller() -> None:
        with pytest.raises(ACPError) as exc_info:
            await conn.send_request("session/request_permission", {"sessionId": "s1"})
        captured_error.append(exc_info.value)

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)
        tg.start_soon(caller)

        sent = decode_json(await s2c_recv.receive())
        assert sent["method"] == "session/request_permission"
        assert conn.pending_count == 1

        await c2s_send.aclose()

    assert len(captured_error) == 1
    assert captured_error[0].code == ACP_REQUEST_CANCELLED
    assert conn.pending_count == 0


@pytest.mark.anyio
async def test_acp_connection_outbound_error_response_and_unknown_id_ignored() -> None:
    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, request_timeout=5.0)
    captured_error: list[ACPError] = []

    async def caller() -> None:
        with pytest.raises(ACPError) as exc_info:
            await conn.send_request("fs/read_text_file", {"path": "missing.txt"})
        captured_error.append(exc_info.value)

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)
        tg.start_soon(caller)

        sent = decode_json(await s2c_recv.receive())
        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": "unknown-999", "result": {}}))
        await c2s_send.send(
            encode_json(
                {
                    "jsonrpc": "2.0",
                    "id": sent["id"],
                    "error": {
                        "code": ACP_RESOURCE_NOT_FOUND,
                        "message": "File not found",
                        "data": {"path": "missing.txt"},
                    },
                }
            )
        )
        await c2s_send.aclose()

    assert len(captured_error) == 1
    assert captured_error[0].code == ACP_RESOURCE_NOT_FOUND
    assert captured_error[0].message == "File not found"
    assert captured_error[0].data == {"path": "missing.txt"}


@pytest.mark.anyio
async def test_acp_connection_handler_error_mapping_and_missing_handler() -> None:
    transport_none, c2s_none, s2c_none = make_transport_pair()
    conn_none = ACPConnection(transport_none)
    await c2s_none.send(encode_json({"jsonrpc": "2.0", "id": 1, "method": "unknown/method"}))
    await c2s_none.aclose()
    await conn_none.run()
    missing_resp = decode_json(await s2c_none.receive())
    assert missing_resp["id"] == 1
    assert missing_resp["error"]["code"] == METHOD_NOT_FOUND

    async def on_request(method: str, params: dict[str, Any], connection: ACPConnection) -> Any:
        if method == "acp/err":
            raise ACPError(ACP_RESOURCE_NOT_FOUND, "Missing session", data={"sessionId": "s1"})
        msg = "sensitive internal detail"
        raise RuntimeError(msg)

    async def on_notification(method: str, params: dict[str, Any], connection: ACPConnection) -> None:
        msg = "notification failure"
        raise RuntimeError(msg)

    transport, c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport, on_request=on_request, on_notification=on_notification)

    await c2s_send.send(encode_json({"jsonrpc": "2.0", "method": "notify/boom"}))
    await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 10, "method": "acp/err"}))
    await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 11, "method": "internal/boom"}))
    await c2s_send.aclose()
    await conn.run()

    responses = [decode_json(await s2c_recv.receive()), decode_json(await s2c_recv.receive())]
    by_id = {resp["id"]: resp for resp in responses}

    assert by_id[10]["error"] == {
        "code": ACP_RESOURCE_NOT_FOUND,
        "message": "Missing session",
        "data": {"sessionId": "s1"},
    }
    assert by_id[11]["error"] == {"code": INTERNAL_ERROR, "message": "Internal error"}


@pytest.mark.anyio
async def test_acp_connection_send_notification_serializes_struct_and_close() -> None:
    transport, _c2s_send, s2c_recv = make_transport_pair()
    conn = ACPConnection(transport)

    await conn.send_notification(
        "session/update",
        SessionUpdateNotification(session_id="sess-1", update={"sessionUpdate": "agent_message_chunk"}),
    )
    frame = decode_json(await s2c_recv.receive())
    assert frame == {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": "sess-1", "update": {"sessionUpdate": "agent_message_chunk"}},
    }
    assert "id" not in frame

    await conn.close()
    assert transport.closed is True

    with pytest.raises(ACPError) as exc_info:
        await conn.send_notification("session/update", {})
    assert exc_info.value.code == ACP_REQUEST_CANCELLED


@pytest.mark.anyio
async def test_acp_connection_max_concurrent_requests_rejects_excess_and_allows_notifications() -> None:
    """Inbound requests beyond max_concurrent_requests fail with INTERNAL_ERROR while notifications still run."""
    transport, c2s_send, s2c_recv = make_transport_pair()
    first_started = anyio.Event()
    unblock_first = anyio.Event()
    received_notifications: list[str] = []

    async def on_request(method: str, params: dict[str, Any], connection: ACPConnection) -> dict[str, Any]:
        del params, connection
        first_started.set()
        await unblock_first.wait()
        return {"handled": method}

    async def on_notification(method: str, params: dict[str, Any], connection: ACPConnection) -> None:
        del params, connection
        received_notifications.append(method)
        unblock_first.set()

    conn = ACPConnection(
        transport,
        on_request=on_request,
        on_notification=on_notification,
        max_concurrent_requests=1,
    )

    async with anyio.create_task_group() as tg:
        tg.start_soon(conn.run)

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 1, "method": "session/prompt", "params": {}}))
        await first_started.wait()

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "id": 2, "method": "session/list", "params": {}}))
        excess_resp = decode_json(await s2c_recv.receive())
        assert excess_resp["id"] == 2
        assert excess_resp["error"]["code"] == INTERNAL_ERROR
        assert "concurrent" in excess_resp["error"]["message"].lower()

        await c2s_send.send(encode_json({"jsonrpc": "2.0", "method": "session/cancel", "params": {}}))
        first_resp = decode_json(await s2c_recv.receive())
        assert first_resp == {"jsonrpc": "2.0", "id": 1, "result": {"handled": "session/prompt"}}
        assert received_notifications == ["session/cancel"]

        await c2s_send.aclose()

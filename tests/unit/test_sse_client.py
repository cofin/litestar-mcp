"""Unit tests for client-side SSE parsing in ``litestar_mcp.core.sse_client``."""

import contextlib
from collections.abc import AsyncIterator

import httpx
import pytest

from litestar_mcp.core.sse_client import EventSource, ServerSentEvent, SSEError


class _ClosingAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.closed = True

    async def aclose(self) -> None:
        self.closed = True


def _async_response(
    chunks: list[bytes], *, content_type: str = "text/event-stream; charset=utf-8"
) -> tuple[httpx.Response, _ClosingAsyncStream]:
    stream = _ClosingAsyncStream(chunks)
    response = httpx.Response(
        200,
        headers={"content-type": content_type},
        stream=stream,
        request=httpx.Request("GET", "https://example.test/events"),
    )
    return response, stream


def test_sse_error_subclasses_httpx_transport_error() -> None:
    assert issubclass(SSEError, httpx.TransportError)
    assert issubclass(SSEError, httpx.HTTPError)


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b"data: hello\n\n"], [ServerSentEvent(event="message", data="hello", id="", retry=None)]),
        (
            [b"event: custom\r\ndata: line1\r\ndata: line2\r\n\r\n"],
            [ServerSentEvent(event="custom", data="line1\nline2", id="", retry=None)],
        ),
        ([b"data: cr\r", b"\n\r", b"\n"], [ServerSentEvent(event="message", data="cr", id="", retry=None)]),
        ([b"data: solo-cr\r\r"], [ServerSentEvent(event="message", data="solo-cr", id="", retry=None)]),
        (
            [b": comment line\nid: 7\nretry: 1200\ndata: first\n\ndata: second\n\n"],
            [
                ServerSentEvent(event="message", data="first", id="7", retry=1200),
                ServerSentEvent(event="message", data="second", id="7", retry=None),
            ],
        ),
        (
            [b"id: 5\ndata: a\n\nid: bad\x00id\ndata: b\n\n"],
            [
                ServerSentEvent(event="message", data="a", id="5", retry=None),
                ServerSentEvent(event="message", data="b", id="5", retry=None),
            ],
        ),
        ([b"retry: not-an-int\ndata: ok\n\n"], [ServerSentEvent(event="message", data="ok", id="", retry=None)]),
        ([b"data: a\n", b"data: b\n", b"\n"], [ServerSentEvent(event="message", data="a\nb", id="", retry=None)]),
        ([b"data: trailing\r"], [ServerSentEvent(event="message", data="trailing", id="", retry=None)]),
        ([b"data: trailing\r\n"], []),
        ([b"data: flushed\r", b"\n"], []),
        ([b"data: flushed\r", b"\r"], [ServerSentEvent(event="message", data="flushed", id="", retry=None)]),
    ],
)
@pytest.mark.anyio
async def test_event_source_async_parsing(chunks: list[bytes], expected: list[ServerSentEvent]) -> None:
    response, stream = _async_response(chunks)
    received = [event async for event in EventSource(response)]
    assert received == expected
    assert stream.closed


@pytest.mark.parametrize("content_type", ["", "application/json", "text/plain"])
@pytest.mark.anyio
async def test_event_source_rejects_non_sse_content_type(content_type: str) -> None:
    response, _ = _async_response([b"data: hi\n\n"], content_type=content_type)
    with pytest.raises(SSEError, match="text/event-stream"):
        async for _ in EventSource(response):
            pass


@pytest.mark.parametrize(
    "chunks", [[b"data: " + b"x" * 32 + b"\n\n"], [b"data: " + b"x" * 32], [b"data: " + b"x" * 10, b"y" * 20]]
)
@pytest.mark.anyio
async def test_event_source_enforces_max_event_size_including_unterminated_line(chunks: list[bytes]) -> None:
    response, stream = _async_response(chunks)
    with pytest.raises(SSEError, match="byte limit"):
        async for _ in EventSource(response, max_event_size=24):
            pass
    assert stream.closed


@pytest.mark.anyio
async def test_event_source_closes_stream_on_early_break() -> None:
    response, stream = _async_response([b"data: first\n\n", b"data: second\n\n"])
    async with contextlib.aclosing(aiter(EventSource(response))) as events:
        async for event in events:
            assert event.data == "first"
            break
    assert stream.closed

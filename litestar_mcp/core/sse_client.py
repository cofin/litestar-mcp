"""Client-side Server-Sent Events (SSE) parser for ``httpx`` responses.

Derived from httpx-sse (https://github.com/florimondmanca/httpx-sse).

MIT License

Copyright (c) 2022 Florimond Manca

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

from collections.abc import AsyncGenerator, Iterator
from typing import TYPE_CHECKING

import msgspec

from litestar_mcp._http import TransportErrorBase

if TYPE_CHECKING:
    import httpx

DEFAULT_MAX_EVENT_SIZE_BYTES = 1_048_576

__all__ = ("DEFAULT_MAX_EVENT_SIZE_BYTES", "EventSource", "SSEError", "ServerSentEvent")


class SSEError(TransportErrorBase):
    """Error raised while connecting to or framing a server-sent events response."""


class ServerSentEvent(msgspec.Struct, frozen=True, gc=False):
    """Decoded server-sent event frame."""

    event: str = "message"
    """Event type name, defaulting to ``"message"``."""
    data: str = ""
    """Joined ``data:`` payload lines."""
    id: str = ""
    """Last non-NUL ``id:`` value seen on the stream."""
    retry: int | None = None
    """Optional reconnection delay in milliseconds."""


class _SSEEventDecoder:
    def __init__(self, max_event_size: int | None = None) -> None:
        self._max_event_size = max_event_size
        self._event = ""
        self._data: list[str] = []
        self._event_size = 0
        self._last_event_id = ""
        self._retry: int | None = None
        self._pending = False

    def decode(self, line: str) -> ServerSentEvent | None:
        if not line:
            self._event_size = 0
            if not self._pending:
                return None

            sse = ServerSentEvent(
                event=self._event or "message", data="\n".join(self._data), id=self._last_event_id, retry=self._retry
            )
            self._event = ""
            self._data = []
            self._retry = None
            self._pending = False
            return sse

        if line.startswith(":"):
            return None

        self._event_size += len(line.encode("utf-8"))
        self._check_size()

        fieldname, _, value = line.partition(":")
        value = value.removeprefix(" ")

        if fieldname == "event":
            self._event = value
            self._pending = True
        elif fieldname == "data":
            self._data.append(value)
            self._pending = True
        elif fieldname == "id":
            if "\0" not in value:
                self._last_event_id = value
                self._pending = True
        elif fieldname == "retry":
            try:
                self._retry = int(value)
                self._pending = True
            except ValueError:
                pass

        return None

    def check_pending(self, pending_size: int) -> None:
        """Bound bytes buffered for the current event, including an unterminated trailing line."""
        self._check_size(pending_size)

    def _check_size(self, pending_size: int = 0) -> None:
        if self._max_event_size is not None and self._event_size + pending_size > self._max_event_size:
            msg = f"Server-sent event exceeded the {self._max_event_size} byte limit."
            raise SSEError(msg)


class _SSELineDecoder:
    def __init__(self) -> None:
        self._parts: list[str] = []
        self._pending_size = 0
        self._trailing_cr = False

    @property
    def pending_size(self) -> int:
        return self._pending_size

    def decode(self, text: str) -> list[str]:
        if self._trailing_cr:
            text = "\r" + text
            self._trailing_cr = False
        if text.endswith("\r"):
            self._trailing_cr = True
            text = text[:-1]

        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in text:
            self._append(text)
            return []

        lines = text.split("\n")
        self._append(lines[0])
        lines[0] = self._consume_pending()
        self._append(lines.pop())
        return lines

    def flush(self) -> list[str]:
        if self._trailing_cr:
            self._append("\n")
            self._trailing_cr = False
        buffer = self._consume_pending()
        if not buffer:
            return []
        return buffer.split("\n")

    def _append(self, text: str) -> None:
        if text:
            self._parts.append(text)
            self._pending_size += len(text.encode("utf-8"))

    def _consume_pending(self) -> str:
        pending = "".join(self._parts)
        self._parts = []
        self._pending_size = 0
        return pending


class _SSEParser:
    def __init__(self, max_event_size: int | None = None) -> None:
        self._event_decoder = _SSEEventDecoder(max_event_size)
        self._line_decoder = _SSELineDecoder()

    def decode(self, text: str) -> Iterator[ServerSentEvent]:
        yield from self._decode_lines(self._line_decoder.decode(text))
        self._event_decoder.check_pending(self._line_decoder.pending_size)

    def flush(self) -> Iterator[ServerSentEvent]:
        yield from self._decode_lines(self._line_decoder.flush())

    def _decode_lines(self, lines: list[str]) -> Iterator[ServerSentEvent]:
        for line in lines:
            sse = self._event_decoder.decode(line)
            if sse is not None:
                yield sse


class EventSource:
    """Streaming server-sent events consumer wrapping an ``httpx.Response``."""

    def __init__(self, response: "httpx.Response", max_event_size: int | None = DEFAULT_MAX_EVENT_SIZE_BYTES) -> None:
        """Initialize an SSE consumer for ``response``.

        Args:
            response: Streaming ``httpx.Response`` to decode.
            max_event_size: Maximum UTF-8 bytes allowed per event, or ``None`` for unlimited.
        """
        self._response = response
        self._max_event_size = max_event_size

    def _check_content_type(self) -> None:
        raw_content_type = self._response.headers.get("content-type", "")
        content_type, _, _ = str(raw_content_type).partition(";")
        if content_type.strip().lower() != "text/event-stream":
            msg = f"Expected response with content type 'text/event-stream', got {content_type.strip()!r}."
            raise SSEError(msg)

    async def __aiter__(self) -> AsyncGenerator[ServerSentEvent, None]:
        """Asynchronously yield decoded ``ServerSentEvent`` frames."""
        self._check_content_type()
        parser = _SSEParser(self._max_event_size)
        try:
            async for chunk in self._response.aiter_text():
                for sse in parser.decode(chunk):
                    yield sse
            for sse in parser.flush():
                yield sse
        finally:
            await self._response.aclose()

"""Incremental decoder for AWS ``application/vnd.amazon.eventstream`` frames."""

import struct
import zlib

import msgspec

__all__ = ("EventStreamDecoder", "EventStreamFrameError", "EventStreamMessage")

_PRELUDE_LEN = 12
_MIN_MESSAGE_LEN = 16
_HEADER_TYPE_STRING = 7
_FIXED_HEADER_LENGTHS: "dict[int, int]" = {
    0: 0,
    1: 0,
    2: 1,
    3: 2,
    4: 4,
    5: 8,
    8: 8,
    9: 16,
}
_VARIABLE_HEADER_TYPES: "frozenset[int]" = frozenset({6, 7})


class EventStreamFrameError(ValueError):
    """Raised when an AWS event-stream frame fails framing or CRC32 validation."""


class EventStreamMessage(msgspec.Struct, frozen=True, gc=False, kw_only=True):
    """One decoded AWS event-stream message."""

    message_type: "str"
    """Value of the ``:message-type`` header (for example ``event`` or ``exception``)."""
    event_type: "str"
    """Value of the ``:event-type`` header when present."""
    exception_type: "str"
    """Value of the ``:exception-type`` header when present."""
    payload: "bytes"
    """Raw UTF-8 JSON payload bytes extracted from the message body."""


class EventStreamDecoder:
    """Incremental AWS event-stream binary decoder enforcing a per-frame size limit."""

    __slots__ = ("_buffer", "_max_frame_bytes")

    def __init__(self, max_frame_bytes: "int" = 1_048_576) -> "None":
        """Initialize the decoder with a maximum frame size in bytes."""
        if isinstance(max_frame_bytes, bool) or max_frame_bytes < _MIN_MESSAGE_LEN:
            msg = f"max_frame_bytes must be at least {_MIN_MESSAGE_LEN}"
            raise ValueError(msg)
        self._buffer = bytearray()
        self._max_frame_bytes = max_frame_bytes

    def feed(self, chunk: "bytes") -> "list[EventStreamMessage]":
        """Feed a chunk of bytes and return all complete decoded messages."""
        if not chunk:
            return []
        self._buffer.extend(chunk)
        messages: list[EventStreamMessage] = []
        offset = 0
        view = memoryview(self._buffer)
        buf_len = len(view)
        try:
            while buf_len - offset >= _PRELUDE_LEN:
                with view[offset : offset + _PRELUDE_LEN] as prelude:
                    total_len, headers_len = _checked_prelude(prelude, self._max_frame_bytes)
                if buf_len - offset < total_len:
                    break
                with view[offset : offset + total_len] as frame:
                    messages.append(_parse_message(frame, headers_len))
                offset += total_len
        finally:
            view.release()
            if offset:
                del self._buffer[:offset]
        return messages

    def finish(self) -> "None":
        """Verify no truncated frame bytes remain at end of stream."""
        if self._buffer:
            msg = "AWS event stream ended with a truncated frame"
            raise EventStreamFrameError(msg)


def _checked_prelude(prelude: "memoryview", max_frame_bytes: "int") -> "tuple[int, int]":
    total_len, headers_len, prelude_crc = struct.unpack_from(">III", prelude, 0)
    with prelude[:8] as crc_slice:
        computed_crc = zlib.crc32(crc_slice) & 0xFFFFFFFF
    if computed_crc != prelude_crc:
        msg = "AWS event stream prelude CRC mismatch"
        raise EventStreamFrameError(msg)
    if total_len < _MIN_MESSAGE_LEN or total_len > max_frame_bytes or headers_len > total_len - _MIN_MESSAGE_LEN:
        msg = "AWS event stream frame prelude is invalid or exceeds size limit"
        raise EventStreamFrameError(msg)
    return total_len, headers_len


def _parse_headers(headers: "memoryview") -> "tuple[str, str, str]":
    headers_len = len(headers)
    message_type = ""
    event_type = ""
    exception_type = ""
    pos = 0
    while pos < headers_len:
        name_len = headers[pos]
        pos += 1
        if pos + name_len >= headers_len:
            msg = "AWS event stream header is truncated"
            raise EventStreamFrameError(msg)
        name = bytes(headers[pos : pos + name_len])
        pos += name_len
        value_type = headers[pos]
        pos += 1

        fixed_len = _FIXED_HEADER_LENGTHS.get(value_type)
        if fixed_len is not None:
            value_len = fixed_len
        elif value_type in _VARIABLE_HEADER_TYPES:
            if pos + 2 > headers_len:
                msg = "AWS event stream variable header length is truncated"
                raise EventStreamFrameError(msg)
            (value_len,) = struct.unpack_from(">H", headers, pos)
            pos += 2
        else:
            msg = "AWS event stream header type is invalid"
            raise EventStreamFrameError(msg)

        if pos + value_len > headers_len:
            msg = "AWS event stream header value is truncated"
            raise EventStreamFrameError(msg)
        if value_type == _HEADER_TYPE_STRING:
            try:
                text = bytes(headers[pos : pos + value_len]).decode("utf-8")
            except UnicodeDecodeError as exc:
                msg = "AWS event stream string header is not valid UTF-8"
                raise EventStreamFrameError(msg) from exc
            if name == b":message-type":
                message_type = text
            elif name == b":event-type":
                event_type = text
            elif name == b":exception-type":
                exception_type = text
        pos += value_len
    return message_type, event_type, exception_type


def _parse_message(frame: "memoryview", headers_len: "int") -> "EventStreamMessage":
    total_len = len(frame)
    (message_crc,) = struct.unpack_from(">I", frame, total_len - 4)
    with frame[: total_len - 4] as body_slice:
        computed_crc = zlib.crc32(body_slice) & 0xFFFFFFFF
    if computed_crc != message_crc:
        msg = "AWS event stream message CRC mismatch"
        raise EventStreamFrameError(msg)

    headers_end = _PRELUDE_LEN + headers_len
    with frame[headers_end : total_len - 4] as payload_slice:
        payload = bytes(payload_slice)
    with frame[_PRELUDE_LEN:headers_end] as headers:
        message_type, event_type, exception_type = _parse_headers(headers)

    return EventStreamMessage(
        message_type=message_type,
        event_type=event_type,
        exception_type=exception_type,
        payload=payload,
    )

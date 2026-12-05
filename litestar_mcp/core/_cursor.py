"""Opaque cursor encoding shared by paginated list endpoints.

The package-private leading underscore marks this module as internal: the
encoding is an implementation detail and clients must treat cursors as opaque.
"""

import base64
import binascii
import sys

_MAX_CURSOR_LENGTH = 64


def encode_cursor(offset: "int") -> "str":
    """Encode a non-negative integer pagination offset into an opaque URL-safe base64 cursor."""
    if type(offset) is not int or offset < 0:
        msg = "Cursor offset must be a non-negative integer"
        raise ValueError(msg)
    return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii")


def decode_cursor(cursor: "str") -> "int":
    """Decode an opaque pagination cursor back into a non-negative integer offset."""
    if not isinstance(cursor, str) or not cursor or len(cursor) > _MAX_CURSOR_LENGTH:
        msg = "Invalid cursor"
        raise ValueError(msg)
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
    except (ValueError, binascii.Error) as exc:
        msg = "Invalid cursor"
        raise ValueError(msg) from exc
    if not raw or not raw.isdigit():
        msg = "Invalid cursor"
        raise ValueError(msg)
    offset = int(raw)
    if offset < 0 or offset > sys.maxsize or encode_cursor(offset) != cursor:
        msg = "Invalid cursor"
        raise ValueError(msg)
    return offset

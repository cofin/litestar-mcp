"""AWS Signature Version 4 request header signing using the Python standard library."""

import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import urlsplit

import msgspec

__all__ = ("SigV4Credentials", "sign_sigv4_headers")

_PERCENT_BYTE = 0x25
_UNRESERVED: "frozenset[int]" = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


class SigV4Credentials(msgspec.Struct, frozen=True, gc=False, kw_only=True):
    """Credentials and scope for signing one AWS SigV4 request."""

    service: "str"
    """AWS service signing name (for example ``bedrock``)."""
    region: "str"
    """AWS region identifier (for example ``us-east-1``)."""
    access_key_id: "str"
    """AWS access key ID."""
    secret_access_key: "str"
    """AWS secret access key."""
    session_token: "str | None" = None
    """Optional temporary AWS session token."""

    def __repr__(self) -> "str":
        """Return a redacted representation omitting secret values."""
        token_repr = "'<redacted>'" if self.session_token is not None else "None"
        return (
            f"SigV4Credentials(service={self.service!r}, region={self.region!r}, "
            f"access_key_id={self.access_key_id!r}, secret_access_key='<redacted>', "
            f"session_token={token_repr})"
        )


def sign_sigv4_headers(
    credentials: "SigV4Credentials",
    method: "str",
    url: "str",
    payload: "bytes",
    content_type: "str",
    *,
    now_unix: "int | None" = None,
) -> "dict[str, str]":
    """Sign one HTTP request with AWS4-HMAC-SHA256 and return lowercase headers.

    Args:
        credentials: AWS SigV4 scope and credentials.
        method: HTTP request method.
        url: Absolute HTTP or HTTPS request URL.
        payload: Raw UTF-8 request body bytes.
        content_type: Value of the ``content-type`` header to sign.
        now_unix: Optional UTC Unix timestamp in seconds for deterministic signing.

    Returns:
        Mapping containing ``content-type``, ``host``, ``x-amz-content-sha256``,
        ``x-amz-date``, optional ``x-amz-security-token``, and ``authorization``.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        msg = "Invalid URL for AWS SigV4 signing"
        raise ValueError(msg)
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError as exc:
        msg = "Invalid URL port for AWS SigV4 signing"
        raise ValueError(msg) from exc
    default_port = 443 if parsed.scheme == "https" else 80
    host_header = f"{host}:{port}" if port is not None and port != default_port else host

    if now_unix is None:
        timestamp = datetime.now(tz=timezone.utc)
    else:
        try:
            timestamp = datetime.fromtimestamp(now_unix, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            msg = "Invalid timestamp for AWS SigV4 signing"
            raise ValueError(msg) from exc

    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    datestamp = timestamp.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    header_pairs: list[tuple[str, str]] = [
        ("content-type", content_type.strip()),
        ("host", host_header),
        ("x-amz-content-sha256", payload_hash),
        ("x-amz-date", amz_date),
    ]
    if credentials.session_token is not None:
        header_pairs.append(("x-amz-security-token", credentials.session_token.strip()))
    header_pairs.sort()

    canonical_headers = "".join(f"{name}:{value}\n" for name, value in header_pairs)
    signed_headers = ";".join(name for name, _ in header_pairs)
    canonical_request = "\n".join(
        (
            method.upper(),
            _canonical_uri(parsed.path, double_encode=credentials.service != "s3"),
            _canonical_query(parsed.query),
            canonical_headers,
            signed_headers,
            payload_hash,
        )
    )
    scope = f"{datestamp}/{credentials.region}/{credentials.service}/aws4_request"
    string_to_sign = "\n".join(
        (
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        )
    )

    k_date = _hmac_sha256(f"AWS4{credentials.secret_access_key}".encode(), datestamp.encode("ascii"))
    k_region = _hmac_sha256(k_date, credentials.region.encode("utf-8"))
    k_service = _hmac_sha256(k_region, credentials.service.encode("utf-8"))
    k_signing = _hmac_sha256(k_service, b"aws4_request")
    signature = _hmac_sha256(k_signing, string_to_sign.encode("utf-8")).hex()

    result = dict(header_pairs)
    result["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credentials.access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return result


def _hmac_sha256(key: "bytes", message: "bytes") -> "bytes":
    return hmac.new(key, message, hashlib.sha256).digest()


def _encode_rfc3986(data: "bytes") -> "str":
    return "".join(chr(byte) if byte in _UNRESERVED else f"%{byte:02X}" for byte in data)


def _percent_decode(text: "str") -> "bytes":
    raw = text.encode("utf-8")
    out = bytearray()
    index = 0
    length = len(raw)
    while index < length:
        if raw[index] == _PERCENT_BYTE and index + 2 < length:
            hex_part = raw[index + 1 : index + 3]
            try:
                out.append(int(hex_part, 16))
            except ValueError:
                out.append(raw[index])
                index += 1
            else:
                index += 3
                continue
        out.append(raw[index])
        index += 1
    return bytes(out)


def _canonical_uri(path: "str", *, double_encode: "bool") -> "str":
    if not path or path == "/":
        return "/"
    encoded_segments: list[str] = []
    for segment in path.split("/"):
        once = _encode_rfc3986(_percent_decode(segment))
        encoded_segments.append(_encode_rfc3986(once.encode("ascii")) if double_encode else once)
    return "/".join(encoded_segments)


def _canonical_query(query: "str") -> "str":
    if not query:
        return ""
    pairs: list[tuple[str, str]] = []
    for item in query.split("&"):
        if not item:
            continue
        name, sep, value = item.partition("=")
        encoded_name = _encode_rfc3986(_percent_decode(name.replace("+", " ")))
        encoded_value = _encode_rfc3986(_percent_decode(value.replace("+", " "))) if sep else ""
        pairs.append((encoded_name, encoded_value))
    pairs.sort()
    return "&".join(f"{name}={value}" for name, value in pairs)

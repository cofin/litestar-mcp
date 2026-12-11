"""SSRF outbound URL guards, redirect-URI allowlisting, and PKCE S256 helpers."""

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import anyio

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = (
    "generate_pkce_pair",
    "resolve_and_validate_url",
    "validate_outbound_url",
    "validate_redirect_uri",
    "verify_pkce_s256",
)

_CONTROL_CHAR_LIMIT = 32
_ASCII_DEL = 127
_HTTP_DEFAULT_PORT = 80
_HTTPS_DEFAULT_PORT = 443
_PKCE_MIN_LENGTH = 43
_PKCE_MAX_LENGTH = 128
_PKCE_VERIFIER_RE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
_DISALLOWED_REDIRECT_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about"})
_LOOPBACK_REDIRECT_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_NAT64_NETWORKS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


def _contains_control_or_whitespace(value: "str") -> "bool":
    return any(ch.isspace() or ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


def _parse_ip_literal(hostname: "str") -> "ipaddress.IPv4Address | ipaddress.IPv6Address | None":
    candidate = hostname.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(candidate)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _is_disallowed_ip(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> "bool":
    candidate: ipaddress.IPv4Address | ipaddress.IPv6Address = ip
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in network for network in _NAT64_NETWORKS):
            return True
        if ip.ipv4_mapped is not None:
            candidate = ip.ipv4_mapped
        else:
            if ip.sixtofour is not None and _is_disallowed_ip(ip.sixtofour):
                return True
            if ip.teredo is not None and any(_is_disallowed_ip(addr) for addr in ip.teredo):
                return True
    return (
        not candidate.is_global
        or candidate.is_private
        or candidate.is_loopback
        or candidate.is_link_local
        or candidate.is_multicast
        or candidate.is_reserved
        or candidate.is_unspecified
    )


def _is_loopback_url(url: "str") -> "bool":
    if not isinstance(url, str) or not url:
        return False
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if not hostname:
        return False
    normalized = hostname.rstrip(".").lower()
    if normalized == "localhost":
        return True
    ip = _parse_ip_literal(hostname)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _pkce_s256_challenge(code_verifier: "str") -> "str":
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def validate_outbound_url(
    url: "str",
    *,
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
) -> "str":
    """Validate an outbound OAuth URL against scheme, credential, fragment, and SSRF rules.

    Args:
        url: Target outbound URL to inspect before performing any network call.
        allow_insecure_http: Permit `http://` URLs when `True`; defaults to `https://` only.
        allow_private_networks: Permit private, loopback, link-local, and non-global IP literals.

    Returns:
        The validated URL string unchanged.

    Raises:
        ValueError: If the URL violates scheme, syntax, userinfo, fragment, or SSRF restrictions.
    """
    if not isinstance(url, str) or not url or _contains_control_or_whitespace(url):
        msg = "Outbound URL must be a non-empty string without whitespace or control characters"
        raise ValueError(msg)
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if not allow_insecure_http:
            msg = "Outbound URL must use the https scheme unless allow_insecure_http=True"
            raise ValueError(msg)
    elif scheme != "https":
        msg = f"Unsupported outbound URL scheme: {parsed.scheme!r}"
        raise ValueError(msg)
    if parsed.fragment or "#" in url:
        msg = "Outbound URL must not contain a URI fragment"
        raise ValueError(msg)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = "Outbound URL must not contain userinfo credentials"
        raise ValueError(msg)
    if "%" in parsed.netloc or "\\" in parsed.netloc:
        msg = "Outbound URL netloc must not contain '%' or '\\'"
        raise ValueError(msg)
    hostname = parsed.hostname
    if not hostname:
        msg = "Outbound URL must include a valid host"
        raise ValueError(msg)
    port = parsed.port
    if port is not None and port <= 0:
        msg = f"Outbound URL contains an invalid port: {port}"
        raise ValueError(msg)
    if not allow_private_networks:
        normalized_host = hostname.rstrip(".").lower()
        if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
            msg = f"Outbound URL host {hostname!r} targets a disallowed loopback host"
            raise ValueError(msg)
        ip = _parse_ip_literal(hostname)
        if ip is not None and _is_disallowed_ip(ip):
            msg = f"Outbound URL targets a disallowed IP address: {ip}"
            raise ValueError(msg)
    return url


async def resolve_and_validate_url(
    url: "str",
    *,
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
) -> "str":
    """Validate an outbound URL and verify all DNS-resolved IP addresses are globally routable.

    Args:
        url: Target outbound URL to validate and resolve.
        allow_insecure_http: Permit `http://` URLs when `True`; defaults to `https://` only.
        allow_private_networks: Skip private-network IP and DNS checks when `True`.

    Returns:
        The validated URL string unchanged.

    Raises:
        ValueError: If URL validation fails, DNS resolution fails, or any resolved IP is disallowed.
    """
    validated = validate_outbound_url(
        url,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    if allow_private_networks:
        return validated
    parsed = urlsplit(validated)
    hostname = parsed.hostname
    if not hostname:
        msg = "Outbound URL must include a valid host"
        raise ValueError(msg)
    if _parse_ip_literal(hostname) is not None:
        return validated
    port = parsed.port or (_HTTPS_DEFAULT_PORT if parsed.scheme.lower() == "https" else _HTTP_DEFAULT_PORT)
    try:
        infos = await anyio.to_thread.run_sync(socket.getaddrinfo, hostname, port)
    except OSError as exc:
        msg = f"Failed to resolve outbound host {hostname!r}"
        raise ValueError(msg) from exc
    if not infos:
        msg = f"Outbound host {hostname!r} did not resolve to any IP address"
        raise ValueError(msg)
    for info in infos:
        raw_ip = info[4][0]
        ip_text = raw_ip.split("%", 1)[0] if isinstance(raw_ip, str) else ""
        try:
            resolved_ip = ipaddress.ip_address(ip_text)
        except ValueError as exc:
            msg = f"Resolved address {raw_ip!r} for {hostname!r} is not a valid IP address"
            raise ValueError(msg) from exc
        if _is_disallowed_ip(resolved_ip):
            msg = f"Outbound host {hostname!r} resolved to disallowed IP address {resolved_ip}"
            raise ValueError(msg)
    return validated


def validate_redirect_uri(
    uri: "str",
    *,
    allowed_redirect_uris: "Sequence[str]" = (),
    allowed_redirect_hosts: "Sequence[str]" = (),
    allow_loopback_http: "bool" = True,
) -> "str":
    """Validate an OAuth 2.1 client `redirect_uri` against strict syntax and allowlist rules.

    Args:
        uri: Client redirect URI to validate.
        allowed_redirect_uris: Exact redirect URIs explicitly permitted.
        allowed_redirect_hosts: Hostnames permitted for `https://` redirect URIs.
        allow_loopback_http: Permit RFC 8252 loopback `http://127.0.0.1`, `http://[::1]`,
            and `http://localhost` redirect URIs.

    Returns:
        The validated redirect URI string unchanged.

    Raises:
        ValueError: If the URI contains forbidden components or is not permitted by the allowlist.
    """
    if not isinstance(uri, str) or not uri or _contains_control_or_whitespace(uri):
        msg = "Redirect URI must be a non-empty string without whitespace or control characters"
        raise ValueError(msg)
    if "*" in uri:
        msg = "Redirect URI must not contain wildcards"
        raise ValueError(msg)
    parsed = urlsplit(uri)
    scheme = parsed.scheme.lower()
    if not scheme:
        msg = "Redirect URI must include a scheme"
        raise ValueError(msg)
    if scheme in _DISALLOWED_REDIRECT_SCHEMES:
        msg = f"Redirect URI uses a disallowed scheme: {parsed.scheme!r}"
        raise ValueError(msg)
    if parsed.fragment or "#" in uri:
        msg = "Redirect URI must not contain a URI fragment"
        raise ValueError(msg)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = "Redirect URI must not contain userinfo credentials"
        raise ValueError(msg)
    if "%" in parsed.netloc or "\\" in parsed.netloc:
        msg = "Redirect URI netloc must not contain '%' or '\\'"
        raise ValueError(msg)
    if parsed.netloc:
        port = parsed.port
        if port is not None and port <= 0:
            msg = f"Redirect URI contains an invalid port: {port}"
            raise ValueError(msg)

    if isinstance(allowed_redirect_uris, (str, bytes)):
        msg = "allowed_redirect_uris must be a sequence of URI strings"
        raise TypeError(msg)
    if isinstance(allowed_redirect_hosts, (str, bytes)):
        msg = "allowed_redirect_hosts must be a sequence of host strings"
        raise TypeError(msg)

    if uri in set(allowed_redirect_uris):
        return uri

    hostname = parsed.hostname.lower() if parsed.hostname else ""
    if scheme == "https" and hostname:
        normalized_hosts = {
            host.strip().lower()
            for host in allowed_redirect_hosts
            if isinstance(host, str) and host.strip() and "*" not in host
        }
        if hostname in normalized_hosts or parsed.netloc.lower() in normalized_hosts:
            return uri

    if allow_loopback_http and scheme == "http" and hostname in _LOOPBACK_REDIRECT_HOSTS:
        return uri

    msg = f"Redirect URI is not permitted by allowlist: {uri!r}"
    raise ValueError(msg)


def generate_pkce_pair(length: "int" = 64) -> "tuple[str, str]":
    """Generate a cryptographically random RFC 7636 PKCE `S256` `(code_verifier, code_challenge)` pair.

    Args:
        length: Verifier character length in the RFC 7636 range `[43, 128]`.

    Returns:
        Two-tuple `(code_verifier, code_challenge)` where `code_challenge` is the unpadded
        base64url-encoded SHA-256 digest of `code_verifier`.

    Raises:
        ValueError: If `length` is not an integer within `[43, 128]`.
    """
    if isinstance(length, bool) or not isinstance(length, int) or not (_PKCE_MIN_LENGTH <= length <= _PKCE_MAX_LENGTH):
        msg = f"PKCE verifier length must be an integer between {_PKCE_MIN_LENGTH} and {_PKCE_MAX_LENGTH}, got {length}"
        raise ValueError(msg)
    verifier = secrets.token_urlsafe(length)[:length]
    challenge = _pkce_s256_challenge(verifier)
    return verifier, challenge


def verify_pkce_s256(code_verifier: "str", code_challenge: "str") -> "bool":
    """Verify an RFC 7636 PKCE `S256` `code_verifier` against an expected `code_challenge`.

    Args:
        code_verifier: Client-supplied PKCE verifier string.
        code_challenge: Stored unpadded base64url SHA-256 challenge string.

    Returns:
        `True` if `code_verifier` satisfies RFC 7636 syntax rules and matches `code_challenge`
        in constant time; otherwise `False`.
    """
    if _PKCE_VERIFIER_RE.fullmatch(code_verifier) is None or not code_challenge:
        return False
    expected = _pkce_s256_challenge(code_verifier)
    return hmac.compare_digest(expected, code_challenge)

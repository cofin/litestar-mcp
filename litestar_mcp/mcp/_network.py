"""Cycle-free outbound URL SSRF and DNS resolution guards for MCP clients and proxies."""

import ipaddress
import socket
import urllib.parse

import anyio.to_thread
import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError

__all__ = (
    "OutboundURLPolicy",
    "URLPolicyError",
    "resolve_and_validate_url",
    "validate_outbound_url",
)

_HTTP_DEFAULT_PORT = 80
_HTTPS_DEFAULT_PORT = 443
_MIN_PORT = 1
_MAX_PORT = 65535
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_C1_CONTROL_MAX = 0x9F
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


class URLPolicyError(LitestarMCPError, ValueError):
    """Raised when an outbound URL violates scheme, host allowlist, or SSRF IP rules."""


class OutboundURLPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Fail-closed policy governing outbound HTTP and HTTPS requests."""

    allowed_hosts: tuple[str, ...] = ()
    """Lowercase hostnames or `host:port` entries allowed for outbound calls."""
    require_host_allowlist: bool = True
    """Require `allowed_hosts` to be non-empty and match the target host."""
    allow_insecure_http: bool = False
    """Allow plain `http://` URLs alongside `https://`."""
    allow_private_networks: bool = False
    """Allow loopback, private, link-local, CGNAT, and reserved IP targets."""


def _has_control_or_whitespace(value: "str") -> "bool":
    """Return `True` when `value` contains whitespace or ASCII/C1 control characters."""
    for ch in value:
        code = ord(ch)
        if ch.isspace() or code < _MIN_PRINTABLE_ASCII or _ASCII_DEL <= code <= _C1_CONTROL_MAX:
            return True
    return False


def _parse_ip_literal(hostname: "str") -> "ipaddress.IPv4Address | ipaddress.IPv6Address | None":
    """Parse canonical or legacy IPv4/IPv6 literals, returning `None` for DNS names."""
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    if ":" not in hostname:
        try:
            packed = socket.inet_aton(hostname)
        except OSError:
            return None
        return ipaddress.IPv4Address(packed)
    return None


def _is_disallowed_ip(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> "bool":
    """Return `True` if `ip` (after unwrapping mapped or embedded IPv4) is non-global or restricted."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_disallowed_ip(ip.ipv4_mapped)
        if ip in _NAT64_WELL_KNOWN_NETWORK or ip in _NAT64_LOCAL_NETWORK:
            return True
        if ip.sixtofour is not None and _is_disallowed_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and (_is_disallowed_ip(ip.teredo[0]) or _is_disallowed_ip(ip.teredo[1])):
            return True
    elif ip in _CGNAT_NETWORK:
        return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _normalize_allowed_hosts(entries: "tuple[str, ...]") -> "set[str]":
    """Normalize configured allowlist entries to lowercase host and canonical IPv6 forms."""
    normalized: set[str] = set()
    for raw in entries:
        entry = raw.strip().lower()
        if not entry:
            continue
        normalized.add(entry)
        if entry.startswith("["):
            closing = entry.find("]")
            if closing != -1:
                inner = entry[1:closing]
                suffix = entry[closing + 1 :]
                try:
                    ip = ipaddress.ip_address(inner)
                except ValueError:
                    continue
                if isinstance(ip, ipaddress.IPv6Address):
                    normalized.add(f"[{ip.compressed}]{suffix}")
        elif ":" in entry:
            try:
                ip = ipaddress.ip_address(entry)
            except ValueError:
                continue
            if isinstance(ip, ipaddress.IPv6Address):
                normalized.add(ip.compressed)
                normalized.add(f"[{ip.compressed}]")
    return normalized


def _host_allowlist_candidates(
    hostname: "str",
    effective_port: "int",
    ip_literal: "ipaddress.IPv4Address | ipaddress.IPv6Address | None",
) -> "set[str]":
    """Return normalized lowercase host and `host:port` candidates for allowlist matching."""
    if isinstance(ip_literal, ipaddress.IPv6Address):
        compressed = ip_literal.compressed
        return {
            hostname,
            f"[{hostname}]",
            f"[{hostname}]:{effective_port}",
            compressed,
            f"[{compressed}]",
            f"[{compressed}]:{effective_port}",
        }
    return {hostname, f"{hostname}:{effective_port}"}


def _split_and_check_scheme(url: "str", *, allow_insecure_http: "bool") -> "tuple[urllib.parse.SplitResult, str]":
    """Parse `url` and validate syntax, fragment absence, and HTTP/HTTPS scheme."""
    if not isinstance(url, str) or not url or _has_control_or_whitespace(url):
        msg = "Outbound URL must be a non-empty string without whitespace or control characters"
        raise URLPolicyError(msg)
    if "#" in url:
        msg = "Outbound URL must not contain a URI fragment"
        raise URLPolicyError(msg)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        msg = f"Invalid outbound URL syntax: {exc}"
        raise URLPolicyError(msg) from exc
    if parsed.fragment:
        msg = "Outbound URL must not contain a URI fragment"
        raise URLPolicyError(msg)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if not allow_insecure_http:
            msg = "Outbound URL must use https unless allow_insecure_http=True"
            raise URLPolicyError(msg)
    elif scheme != "https":
        msg = f"Unsupported outbound URL scheme: {parsed.scheme!r}"
        raise URLPolicyError(msg)
    return parsed, scheme


def _parse_and_check_syntax(url: "str", *, allow_insecure_http: "bool") -> "tuple[str, int]":
    """Validate URL syntax, scheme, authority, and host, returning `(hostname, effective_port)`."""
    parsed, scheme = _split_and_check_scheme(url, allow_insecure_http=allow_insecure_http)
    if not parsed.netloc:
        msg = "Outbound URL must include a valid host"
        raise URLPolicyError(msg)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = "Outbound URL must not contain userinfo credentials"
        raise URLPolicyError(msg)
    if "%" in parsed.netloc or "\\" in parsed.netloc:
        msg = "Outbound URL authority contains disallowed percent or backslash characters"
        raise URLPolicyError(msg)
    try:
        port = parsed.port
    except ValueError as exc:
        msg = f"Outbound URL contains an invalid port: {exc}"
        raise URLPolicyError(msg) from exc
    if port is not None and not (_MIN_PORT <= port <= _MAX_PORT):
        msg = f"Outbound URL port must be between {_MIN_PORT} and {_MAX_PORT}"
        raise URLPolicyError(msg)
    raw_hostname = parsed.hostname
    if not raw_hostname:
        msg = "Outbound URL must include a valid host"
        raise URLPolicyError(msg)
    hostname = raw_hostname.lower()
    if not hostname.isascii():
        try:
            hostname = hostname.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            msg = f"Outbound URL host {raw_hostname!r} is not a valid IDNA hostname"
            raise URLPolicyError(msg) from exc
    if "%" in hostname:
        msg = f"Outbound URL host {hostname!r} contains a disallowed IPv6 zone identifier"
        raise URLPolicyError(msg)
    if hostname.endswith(".") or hostname.startswith(".") or ".." in hostname:
        msg = f"Outbound URL host {hostname!r} contains disallowed leading, trailing, or empty labels"
        raise URLPolicyError(msg)
    effective_port = port if port is not None else (_HTTPS_DEFAULT_PORT if scheme == "https" else _HTTP_DEFAULT_PORT)
    return hostname, effective_port


def _validate_url_components(
    url: "str",
    effective_policy: "OutboundURLPolicy",
) -> "tuple[str, int, ipaddress.IPv4Address | ipaddress.IPv6Address | None]":
    """Validate URL against `effective_policy` and return `(hostname, effective_port, ip_literal)`."""
    hostname, effective_port = _parse_and_check_syntax(url, allow_insecure_http=effective_policy.allow_insecure_http)
    ip_literal = _parse_ip_literal(hostname)

    normalized_allowlist = _normalize_allowed_hosts(effective_policy.allowed_hosts)
    if effective_policy.require_host_allowlist and not normalized_allowlist:
        msg = "Outbound URL rejected because allowed_hosts is empty under fail-closed policy"
        raise URLPolicyError(msg)
    if normalized_allowlist:
        candidates = _host_allowlist_candidates(hostname, effective_port, ip_literal)
        if not (candidates & normalized_allowlist):
            msg = f"Outbound host {hostname!r} is not permitted by allowed_hosts"
            raise URLPolicyError(msg)

    if not effective_policy.allow_private_networks:
        if hostname == "localhost" or hostname.endswith(".localhost"):
            msg = f"Outbound URL host {hostname!r} targets a disallowed loopback host"
            raise URLPolicyError(msg)
        if ip_literal is not None and _is_disallowed_ip(ip_literal):
            msg = f"Outbound URL targets a disallowed IP address: {ip_literal}"
            raise URLPolicyError(msg)

    return hostname, effective_port, ip_literal


def validate_outbound_url(url: "str", *, policy: "OutboundURLPolicy | None" = None) -> "str":
    """Validate an outbound URL synchronously against scheme, allowlist, and SSRF IP rules.

    Args:
        url: Target outbound URL string to validate.
        policy: Optional `OutboundURLPolicy`; defaults to fail-closed `OutboundURLPolicy()`.

    Returns:
        The validated URL string unchanged.

    Raises:
        URLPolicyError: If the URL violates syntax, scheme, host allowlist, or private-network rules.
    """
    effective_policy = policy if policy is not None else OutboundURLPolicy()
    _validate_url_components(url, effective_policy)
    return url


async def resolve_and_validate_url(url: "str", *, policy: "OutboundURLPolicy | None" = None) -> "str":
    """Validate an outbound URL and verify all DNS-resolved IP addresses are globally routable.

    Args:
        url: Target outbound URL string to validate and resolve.
        policy: Optional `OutboundURLPolicy`; defaults to fail-closed `OutboundURLPolicy()`.

    Returns:
        The validated URL string unchanged.

    Raises:
        URLPolicyError: If static validation fails, DNS resolution fails, or any resolved IP is disallowed.
    """
    effective_policy = policy if policy is not None else OutboundURLPolicy()
    hostname, effective_port, ip_literal = _validate_url_components(url, effective_policy)
    if effective_policy.allow_private_networks or ip_literal is not None:
        return url

    try:
        addrinfos = await anyio.to_thread.run_sync(
            socket.getaddrinfo,
            hostname,
            effective_port,
            0,
            socket.SOCK_STREAM,
        )
    except OSError as exc:
        msg = f"Failed to resolve outbound host {hostname!r}: {exc}"
        raise URLPolicyError(msg) from exc

    if not addrinfos:
        msg = f"Outbound host {hostname!r} did not resolve to any IP address"
        raise URLPolicyError(msg)

    for info in addrinfos:
        raw_ip = info[4][0]
        if not isinstance(raw_ip, str) or "%" in raw_ip:
            msg = f"Outbound host {hostname!r} resolved to disallowed address {raw_ip!r}"
            raise URLPolicyError(msg)
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            msg = f"Outbound host {hostname!r} resolved to invalid IP address {raw_ip!r}"
            raise URLPolicyError(msg) from exc
        if _is_disallowed_ip(resolved_ip):
            msg = f"Outbound host {hostname!r} resolved to disallowed IP address {resolved_ip}"
            raise URLPolicyError(msg)

    return url

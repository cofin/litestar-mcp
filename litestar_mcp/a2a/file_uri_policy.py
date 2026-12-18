"""Fail-closed URI validation policy for inbound A2A file references."""

import ipaddress
import socket
import urllib.parse
from typing import Any

import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError

__all__ = (
    "FileUriPolicy",
    "FileUriPolicyError",
    "validate_file_uri",
    "validate_message_file_uris",
)

_MIN_PORT = 1
_MAX_PORT = 65535
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_C1_CONTROL_MAX = 0x9F
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")
_NETWORK_DEFAULT_PORTS: dict[str, int] = {
    "http": 80,
    "ws": 80,
    "https": 443,
    "wss": 443,
    "ftp": 21,
}


class FileUriPolicyError(LitestarMCPError, ValueError):
    """Raised when an A2A file-part URI violates scheme, host, traversal, or SSRF rules."""


class FileUriPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Fail-closed policy governing inbound A2A file-part URIs."""

    allowed_schemes: tuple[str, ...] = ("https",)
    """Lowercase URI schemes permitted for A2A file references."""
    allowed_hosts: tuple[str, ...] = ()
    """Lowercase hostnames or `host:port` entries allowed for network file URIs."""
    require_host_allowlist: bool = True
    """Require `allowed_hosts` to be non-empty and match network file URIs."""
    allow_private_networks: bool = False
    """Allow loopback, private, link-local, CGNAT, and reserved IP targets."""
    allowed_path_prefixes: tuple[str, ...] = ()
    """Optional normalized POSIX path prefixes required when non-empty."""


def _has_control_or_whitespace(value: "str") -> "bool":
    """Return `True` when `value` contains whitespace or ASCII/C1 control characters."""
    for ch in value:
        code = ord(ch)
        if ch.isspace() or code < _MIN_PRINTABLE_ASCII or _ASCII_DEL <= code <= _C1_CONTROL_MAX:
            return True
    return False


def _has_control_chars(value: "str") -> "bool":
    """Return `True` when `value` contains ASCII/C1 control characters."""
    for ch in value:
        code = ord(ch)
        if code < _MIN_PRINTABLE_ASCII or _ASCII_DEL <= code <= _C1_CONTROL_MAX:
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
    effective_port: "int | None",
    ip_literal: "ipaddress.IPv4Address | ipaddress.IPv6Address | None",
) -> "set[str]":
    """Return normalized lowercase host and `host:port` candidates for allowlist matching."""
    if isinstance(ip_literal, ipaddress.IPv6Address):
        compressed = ip_literal.compressed
        candidates = {hostname, f"[{hostname}]", compressed, f"[{compressed}]"}
        if effective_port is not None:
            candidates.add(f"[{hostname}]:{effective_port}")
            candidates.add(f"[{compressed}]:{effective_port}")
        return candidates
    candidates = {hostname}
    if effective_port is not None:
        candidates.add(f"{hostname}:{effective_port}")
    return candidates


def _normalize_hostname(raw_hostname: "str") -> "str":
    """Lowercase, IDNA-normalize, and validate hostname label structure."""
    hostname = raw_hostname.lower()
    if not hostname.isascii():
        try:
            hostname = hostname.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            msg = f"File URI host {raw_hostname!r} is not a valid IDNA hostname"
            raise FileUriPolicyError(msg) from exc
    if hostname.endswith(".") or hostname.startswith(".") or ".." in hostname:
        msg = f"File URI host {hostname!r} contains disallowed leading, trailing, or empty labels"
        raise FileUriPolicyError(msg)
    return hostname


def _parse_port(parsed: "urllib.parse.SplitResult") -> "int | None":
    """Extract and bounds-check an explicit port from a parsed URI."""
    try:
        port = parsed.port
    except ValueError as exc:
        msg = f"File URI contains an invalid port: {exc}"
        raise FileUriPolicyError(msg) from exc
    if port is not None and not (_MIN_PORT <= port <= _MAX_PORT):
        msg = f"File URI port must be between {_MIN_PORT} and {_MAX_PORT}"
        raise FileUriPolicyError(msg)
    return port


def _validate_authority(parsed: "urllib.parse.SplitResult") -> "None":
    """Reject userinfo, percent-encoding, and backslashes in URI authority."""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = "File URI must not contain userinfo credentials"
        raise FileUriPolicyError(msg)
    if "%" in parsed.netloc or "\\" in parsed.netloc:
        msg = "File URI authority contains disallowed percent or backslash characters"
        raise FileUriPolicyError(msg)


def _matches_path_prefix(clean_path: "str", clean_path_with_slash: "str", raw_prefix: "str") -> "bool":
    """Return `True` when `clean_path` matches a configured normalized POSIX prefix."""
    stripped = raw_prefix.strip()
    if not stripped:
        return False
    if ".." in stripped.split("/"):
        msg = "File URI policy allowed_path_prefixes must not contain '..' segments"
        raise FileUriPolicyError(msg)
    prefix_segments = [segment for segment in stripped.split("/") if segment and segment != "."]
    clean_prefix = "/" + "/".join(prefix_segments)
    if clean_prefix == "/":
        return clean_path.startswith("/")
    if stripped.endswith("/"):
        return clean_path_with_slash.startswith(f"{clean_prefix}/")
    return clean_path == clean_prefix or clean_path.startswith(f"{clean_prefix}/")


def _validate_path_and_prefixes(parsed: "urllib.parse.SplitResult", allowed_path_prefixes: "tuple[str, ...]") -> "None":
    """Reject path traversal segments and enforce optional `allowed_path_prefixes`."""
    unquoted_path = urllib.parse.unquote(parsed.path)
    if _has_control_chars(unquoted_path):
        msg = "File URI path contains disallowed control characters"
        raise FileUriPolicyError(msg)
    if "\\" in parsed.path or "\\" in unquoted_path:
        msg = "File URI path must not contain backslashes"
        raise FileUriPolicyError(msg)
    if any(segment == ".." for segment in parsed.path.split("/")) or any(
        segment == ".." for segment in unquoted_path.split("/")
    ):
        msg = "File URI path must not contain '..' traversal segments"
        raise FileUriPolicyError(msg)
    if not allowed_path_prefixes:
        return
    segments = [segment for segment in unquoted_path.split("/") if segment and segment != "."]
    clean_path = "/" + "/".join(segments)
    clean_path_with_slash = f"{clean_path}/" if unquoted_path.endswith("/") and clean_path != "/" else clean_path
    if not any(_matches_path_prefix(clean_path, clean_path_with_slash, prefix) for prefix in allowed_path_prefixes):
        msg = f"File URI path {unquoted_path!r} is not permitted by allowed_path_prefixes"
        raise FileUriPolicyError(msg)


def _validate_network_host(
    parsed: "urllib.parse.SplitResult",
    scheme: "str",
    policy: "FileUriPolicy",
) -> "None":
    """Validate host allowlist and SSRF IP constraints for network URI schemes."""
    if not parsed.netloc or not parsed.hostname:
        msg = "File URI must include a valid host"
        raise FileUriPolicyError(msg)
    port = _parse_port(parsed)
    hostname = _normalize_hostname(parsed.hostname)
    ip_literal = _parse_ip_literal(hostname)
    effective_port = port if port is not None else _NETWORK_DEFAULT_PORTS[scheme]
    normalized_allowlist = _normalize_allowed_hosts(policy.allowed_hosts)
    if policy.require_host_allowlist and not normalized_allowlist:
        msg = "File URI rejected because allowed_hosts is empty under fail-closed policy"
        raise FileUriPolicyError(msg)
    if normalized_allowlist:
        candidates = _host_allowlist_candidates(hostname, effective_port, ip_literal)
        if not (candidates & normalized_allowlist):
            msg = f"File URI host {hostname!r} is not permitted by allowed_hosts"
            raise FileUriPolicyError(msg)
    if not policy.allow_private_networks:
        if hostname == "localhost" or hostname.endswith(".localhost"):
            msg = f"File URI host {hostname!r} targets a disallowed loopback host"
            raise FileUriPolicyError(msg)
        if ip_literal is not None and _is_disallowed_ip(ip_literal):
            msg = f"File URI targets a disallowed IP address: {ip_literal}"
            raise FileUriPolicyError(msg)


def _validate_non_network_host(parsed: "urllib.parse.SplitResult", policy: "FileUriPolicy") -> "None":
    """Enforce optional host allowlist matching for non-network URI schemes."""
    normalized_allowlist = _normalize_allowed_hosts(policy.allowed_hosts)
    if not normalized_allowlist:
        return
    if not parsed.netloc or not parsed.hostname:
        msg = "File URI must include a host matching allowed_hosts"
        raise FileUriPolicyError(msg)
    port = _parse_port(parsed)
    hostname = _normalize_hostname(parsed.hostname)
    ip_literal = _parse_ip_literal(hostname)
    candidates = _host_allowlist_candidates(hostname, port, ip_literal)
    if not (candidates & normalized_allowlist):
        msg = f"File URI host {hostname!r} is not permitted by allowed_hosts"
        raise FileUriPolicyError(msg)


def validate_file_uri(uri: "str", *, policy: "FileUriPolicy | None" = None) -> "str":
    """Validate an A2A file-part URI against scheme, traversal, host, and SSRF rules.

    Args:
        uri: Inbound file-part URI string to validate.
        policy: Optional `FileUriPolicy`; defaults to fail-closed `FileUriPolicy()`.

    Returns:
        The validated URI string unchanged.

    Raises:
        FileUriPolicyError: If the URI violates syntax, scheme, traversal, host allowlist, or SSRF rules.
    """
    if not isinstance(uri, str) or not uri or _has_control_or_whitespace(uri):
        msg = "File URI must be a non-empty string without whitespace or control characters"
        raise FileUriPolicyError(msg)
    if "#" in uri:
        msg = "File URI must not contain a URI fragment"
        raise FileUriPolicyError(msg)
    if "\\" in uri:
        msg = "File URI must not contain backslashes"
        raise FileUriPolicyError(msg)
    try:
        parsed = urllib.parse.urlsplit(uri)
    except ValueError as exc:
        msg = f"Invalid file URI syntax: {exc}"
        raise FileUriPolicyError(msg) from exc

    effective_policy = policy if policy is not None else FileUriPolicy()
    allowed_schemes = {item.strip().lower() for item in effective_policy.allowed_schemes if item.strip()}
    scheme = parsed.scheme.lower()
    if not scheme or scheme not in allowed_schemes:
        msg = f"Unsupported or disallowed file URI scheme: {parsed.scheme!r}"
        raise FileUriPolicyError(msg)

    if parsed.netloc:
        _validate_authority(parsed)
    _validate_path_and_prefixes(parsed, effective_policy.allowed_path_prefixes)

    if scheme in _NETWORK_DEFAULT_PORTS:
        _validate_network_host(parsed, scheme, effective_policy)
    else:
        _validate_non_network_host(parsed, effective_policy)
    return uri


def validate_message_file_uris(message: "Any", *, policy: "FileUriPolicy | None" = None) -> "None":
    """Validate every non-empty `Part.url` carried on an A2A message against `policy`.

    Args:
        message: Inbound A2A message object exposing a `parts` sequence.
        policy: Optional `FileUriPolicy`; defaults to fail-closed `FileUriPolicy()`.

    Raises:
        FileUriPolicyError: If any file part carries an unsafe or disallowed URI.
    """
    effective_policy = policy if policy is not None else FileUriPolicy()
    for part in getattr(message, "parts", ()) or ():
        url = getattr(part, "url", "")
        if isinstance(url, str) and url:
            validate_file_uri(url, policy=effective_policy)

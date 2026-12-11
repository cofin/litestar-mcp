"""Client-side OAuth 2.1 `httpx2.Auth` provider for outbound MCP transports."""

import asyncio
import base64
import copy
import hashlib
import hmac
import ipaddress
import math
import re
import secrets
import time
import urllib.parse
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import anyio
import httpx2
import msgspec
from litestar.exceptions import SerializationException
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
)
from litestar.stores.base import Store

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import (
    OutboundURLPolicy,
    URLPolicyError,
    resolve_and_validate_url,
    validate_outbound_url,
)

if TYPE_CHECKING:
    from typing_extensions import Self

__all__ = (
    "AuthorizationHandler",
    "LitestarStoreOAuthTokenStorage",
    "MemoryOAuthTokenStorage",
    "OAuthClientConfig",
    "OAuthClientError",
    "OAuthClientProvider",
    "OAuthTokenSet",
    "OAuthTokenStorage",
    "generate_pkce_s256",
    "parse_www_authenticate_bearer",
)

AuthorizationHandler = Callable[[str], Awaitable[str]]

_AUTH_SCHEME_BEARER = "Bearer"
_AUTH_METHOD_NONE = "none"
_AUTH_METHOD_BASIC = "client_secret_basic"
_AUTH_METHOD_POST = "client_secret_post"
_PKCE_MIN_LENGTH = 43
_PKCE_MAX_LENGTH = 128
_PKCE_DEFAULT_LENGTH = 64
_PKCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
_STATE_ENTROPY_BYTES = 32
_DEFAULT_TOKEN_SKEW_SECONDS = 30.0
_DEFAULT_TOKEN_TTL_SECONDS = 86_400
_DEFAULT_REGISTRATION_TTL_SECONDS = 86_400 * 7
_DEFAULT_TIMEOUT_SECONDS = 30.0
_HTTP_DEFAULT_PORT = 80
_HTTPS_DEFAULT_PORT = 443
_HTTP_REDIRECT_MIN = 300
_HTTP_ERROR_MIN = 400
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_RFC9110_TCHARS = frozenset("!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_TOKEN68_EXTRA_CHARS = frozenset("/+")
_DISALLOWED_REDIRECT_SCHEMES = frozenset({"javascript", "data", "file", "vbscript"})
_LOOPBACK_REDIRECT_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_URI_SCHEME_RE = re.compile(r"\A[a-z][a-z0-9+.-]*\Z")
_RESERVED_AUTHORIZE_PARAMS = frozenset(
    {
        "response_type",
        "client_id",
        "redirect_uri",
        "scope",
        "state",
        "code_challenge",
        "code_challenge_method",
        "resource",
    }
)


def _default_url_policy() -> "OutboundURLPolicy":
    """Return the default HTTPS-only, public-network-only URL policy for OAuth endpoints."""
    return OutboundURLPolicy(
        require_host_allowlist=False,
        allow_insecure_http=False,
        allow_private_networks=False,
    )


def _has_control_or_whitespace(value: "str") -> "bool":
    """Return `True` when `value` contains whitespace or ASCII control characters."""
    return any(ch.isspace() or ord(ch) < _MIN_PRINTABLE_ASCII or ord(ch) == _ASCII_DEL for ch in value)


def _validate_positive_int(value: "Any", *, field_name: "str") -> "int":
    """Validate that `value` is a positive non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{field_name} must be a positive integer"
        raise ValueError(msg)
    return value


def _validate_non_negative_finite(value: "Any", *, field_name: "str") -> "float":
    """Validate that `value` is a non-negative finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        msg = f"{field_name} must be a non-negative finite number"
        raise ValueError(msg)
    return float(value)


def _validate_positive_finite(value: "Any", *, field_name: "str") -> "float":
    """Validate that `value` is a positive finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{field_name} must be a positive finite number"
        raise ValueError(msg)
    return float(value)


class OAuthClientError(LitestarMCPError):
    """Raised when client-side OAuth discovery, registration, or token exchange fails."""


class OAuthTokenSet(msgspec.Struct, frozen=True, kw_only=True):
    """Persisted OAuth 2.1 access and optional refresh token bundle."""

    access_token: str
    """Bearer access token presented in `Authorization` headers."""
    token_type: str = _AUTH_SCHEME_BEARER
    """Token type returned by the authorization server."""
    expires_at: float | None = None
    """Unix epoch expiration timestamp in seconds, when reported."""
    refresh_token: str | None = None
    """Optional refresh token for renewing expired access tokens."""
    scope: str | None = None
    """Space-separated granted OAuth scope string."""

    def is_expired(self, *, skew_seconds: "float" = _DEFAULT_TOKEN_SKEW_SECONDS) -> "bool":
        """Return `True` when `expires_at` is set and within `skew_seconds` of the current time.

        Args:
            skew_seconds: Early refresh window in seconds subtracted from `expires_at`.

        Returns:
            `True` when the token should be treated as expired, otherwise `False`.

        Raises:
            ValueError: If `skew_seconds` is negative, boolean, or non-finite.
        """
        validated_skew = _validate_non_negative_finite(skew_seconds, field_name="skew_seconds")
        if self.expires_at is None:
            return False
        return time.time() >= (self.expires_at - validated_skew)

    def __repr__(self) -> "str":
        """Return a representation with `access_token` and `refresh_token` redacted."""
        refresh_repr = "'***'" if self.refresh_token is not None else "None"
        return (
            f"OAuthTokenSet(access_token='***', token_type={self.token_type!r}, "
            f"expires_at={self.expires_at!r}, refresh_token={refresh_repr}, scope={self.scope!r})"
        )


@runtime_checkable
class OAuthTokenStorage(Protocol):
    """Async persistence contract for client OAuth tokens and DCR registrations."""

    async def get_tokens(self, server_key: "str") -> "OAuthTokenSet | None":
        """Retrieve cached tokens for `server_key`, or `None` if absent or expired."""
        ...

    async def set_tokens(
        self, server_key: "str", tokens: "OAuthTokenSet", *, expires_in: "int | None" = None
    ) -> "None":
        """Persist `tokens` under `server_key` with an optional integer TTL in seconds."""
        ...

    async def delete_tokens(self, server_key: "str") -> "None":
        """Delete stored tokens for `server_key` if present."""
        ...

    async def get_client_registration(self, server_key: "str") -> "dict[str, Any] | None":
        """Retrieve cached Dynamic Client Registration metadata for `server_key`, or `None`."""
        ...

    async def set_client_registration(
        self, server_key: "str", registration: "Mapping[str, Any]", *, expires_in: "int | None" = None
    ) -> "None":
        """Persist Dynamic Client Registration metadata for `server_key` with an optional TTL."""
        ...


class MemoryOAuthTokenStorage:
    """In-memory `OAuthTokenStorage` implementation for scripts and single-process clients."""

    __slots__ = ("_registrations", "_tokens")

    def __init__(self) -> "None":
        """Initialize empty in-memory token and client registration caches."""
        self._tokens: dict[str, tuple[OAuthTokenSet, float | None]] = {}
        self._registrations: dict[str, tuple[dict[str, Any], float | None]] = {}

    async def get_tokens(self, server_key: "str") -> "OAuthTokenSet | None":
        """Retrieve cached tokens for `server_key`, evicting expired TTL entries."""
        entry = self._tokens.get(server_key)
        if entry is None:
            return None
        tokens, deadline = entry
        if deadline is not None and time.monotonic() >= deadline:
            self._tokens.pop(server_key, None)
            return None
        return tokens

    async def set_tokens(
        self, server_key: "str", tokens: "OAuthTokenSet", *, expires_in: "int | None" = None
    ) -> "None":
        """Store `tokens` for `server_key` with an optional integer TTL in seconds."""
        deadline: float | None = None
        if expires_in is not None:
            ttl = _validate_positive_int(expires_in, field_name="expires_in")
            deadline = time.monotonic() + ttl
        self._tokens[server_key] = (tokens, deadline)

    async def delete_tokens(self, server_key: "str") -> "None":
        """Remove any cached tokens for `server_key`."""
        self._tokens.pop(server_key, None)

    async def get_client_registration(self, server_key: "str") -> "dict[str, Any] | None":
        """Retrieve a defensive copy of cached DCR registration metadata for `server_key`."""
        entry = self._registrations.get(server_key)
        if entry is None:
            return None
        registration, deadline = entry
        if deadline is not None and time.monotonic() >= deadline:
            self._registrations.pop(server_key, None)
            return None
        return copy.deepcopy(registration)

    async def set_client_registration(
        self, server_key: "str", registration: "Mapping[str, Any]", *, expires_in: "int | None" = None
    ) -> "None":
        """Store a defensive copy of DCR registration metadata with an optional integer TTL."""
        deadline: float | None = None
        if expires_in is not None:
            ttl = _validate_positive_int(expires_in, field_name="expires_in")
            deadline = time.monotonic() + ttl
        self._registrations[server_key] = (copy.deepcopy(dict(registration)), deadline)


class LitestarStoreOAuthTokenStorage:
    """Litestar `Store`-backed `OAuthTokenStorage` using single-writer SHA-256 keys and TTLs."""

    __slots__ = ("_key_prefix", "_store")

    def __init__(self, store: "Store", *, key_prefix: "str" = "mcp-client-oauth") -> "None":
        """Initialize `LitestarStoreOAuthTokenStorage` around a Litestar `Store`.

        Args:
            store: Backing Litestar `Store` instance.
            key_prefix: Non-empty prefix prepended to single-writer token and registration keys.

        Raises:
            TypeError: If `store` is not a Litestar `Store` instance.
            ValueError: If `key_prefix` is empty or contains whitespace or control characters.
        """
        raw_store: Any = store
        if not isinstance(raw_store, Store):
            msg = f"store must be a Litestar Store instance, got {type(raw_store).__name__}"
            raise TypeError(msg)
        if not isinstance(key_prefix, str) or not key_prefix or _has_control_or_whitespace(key_prefix):
            msg = "key_prefix must be a non-empty string without whitespace or control characters"
            raise ValueError(msg)
        self._store = store
        self._key_prefix = key_prefix

    def _token_key(self, server_key: "str") -> "str":
        """Derive the deterministic single-writer Store key for a server's token bundle."""
        digest = hashlib.sha256(server_key.encode("utf-8")).hexdigest()
        return f"{self._key_prefix}:tok:{digest}"

    def _registration_key(self, server_key: "str") -> "str":
        """Derive the deterministic single-writer Store key for a server's DCR registration."""
        digest = hashlib.sha256(server_key.encode("utf-8")).hexdigest()
        return f"{self._key_prefix}:reg:{digest}"

    async def get_tokens(self, server_key: "str") -> "OAuthTokenSet | None":
        """Retrieve and decode the stored `OAuthTokenSet` for `server_key`, or `None`."""
        raw = await self._store.get(self._token_key(server_key))
        if raw is None:
            return None
        try:
            return decode_json(raw, target_type=OAuthTokenSet)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
            return None

    async def set_tokens(
        self, server_key: "str", tokens: "OAuthTokenSet", *, expires_in: "int | None" = None
    ) -> "None":
        """Serialize and persist `tokens` in the underlying `Store` with an explicit integer TTL."""
        ttl = (
            _validate_positive_int(expires_in, field_name="expires_in")
            if expires_in is not None
            else _DEFAULT_TOKEN_TTL_SECONDS
        )
        await self._store.set(self._token_key(server_key), encode_json(tokens), expires_in=ttl)

    async def delete_tokens(self, server_key: "str") -> "None":
        """Delete the stored token entry for `server_key` from the underlying `Store`."""
        await self._store.delete(self._token_key(server_key))

    async def get_client_registration(self, server_key: "str") -> "dict[str, Any] | None":
        """Retrieve and decode cached DCR registration metadata for `server_key`, or `None`."""
        raw = await self._store.get(self._registration_key(server_key))
        if raw is None:
            return None
        try:
            decoded = decode_json(raw)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
            return None
        if not isinstance(decoded, dict):
            return None
        return decoded

    async def set_client_registration(
        self, server_key: "str", registration: "Mapping[str, Any]", *, expires_in: "int | None" = None
    ) -> "None":
        """Serialize and persist DCR registration metadata with an explicit integer TTL."""
        ttl = (
            _validate_positive_int(expires_in, field_name="expires_in")
            if expires_in is not None
            else _DEFAULT_REGISTRATION_TTL_SECONDS
        )
        await self._store.set(
            self._registration_key(server_key),
            encode_json(dict(registration)),
            expires_in=ttl,
        )


def _validate_redirect_uri(redirect_uri: "str") -> "None":
    """Validate OAuth redirect URI syntax, scheme safety, and loopback constraints for plain HTTP."""
    if not isinstance(redirect_uri, str) or not redirect_uri or _has_control_or_whitespace(redirect_uri):
        msg = "redirect_uri must be a non-empty URI string without whitespace or control characters"
        raise ValueError(msg)
    if "#" in redirect_uri:
        msg = "redirect_uri must not contain a URI fragment"
        raise ValueError(msg)
    try:
        parsed = urllib.parse.urlsplit(redirect_uri)
    except ValueError as exc:
        msg = f"Invalid redirect_uri syntax: {exc}"
        raise ValueError(msg) from exc
    if parsed.fragment:
        msg = "redirect_uri must not contain a URI fragment"
        raise ValueError(msg)
    scheme = parsed.scheme.lower()
    if not scheme or _URI_SCHEME_RE.match(scheme) is None:
        msg = "redirect_uri must be an absolute URI with a valid scheme"
        raise ValueError(msg)
    if scheme in _DISALLOWED_REDIRECT_SCHEMES:
        msg = f"redirect_uri scheme {parsed.scheme!r} is disallowed"
        raise ValueError(msg)
    if scheme in {"http", "https"}:
        if not parsed.netloc or not parsed.hostname:
            msg = f"redirect_uri {redirect_uri!r} must include a host"
            raise ValueError(msg)
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            msg = "redirect_uri must not contain userinfo credentials"
            raise ValueError(msg)
        if scheme == "http":
            hostname = parsed.hostname.lower()
            if hostname != "localhost":
                try:
                    ip = ipaddress.ip_address(hostname)
                except ValueError as exc:
                    msg = f"Plain HTTP redirect_uri requires a loopback host, got {parsed.hostname!r}"
                    raise ValueError(msg) from exc
                normalized_ip = ip.compressed if isinstance(ip, ipaddress.IPv6Address) else str(ip)
                if normalized_ip not in _LOOPBACK_REDIRECT_HOSTS:
                    msg = f"Plain HTTP redirect_uri requires a loopback host, got {parsed.hostname!r}"
                    raise ValueError(msg)
    elif not parsed.netloc and not parsed.path:
        msg = f"Custom-scheme redirect_uri {redirect_uri!r} must include an authority or path"
        raise ValueError(msg)


class OAuthClientConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Configuration for client-side OAuth 2.1 authentication."""

    redirect_uri: str = "http://127.0.0.1:8765/callback"
    """OAuth redirect URI registered with DCR or paired with a CIMD `client_id`."""
    client_name: str = "litestar-mcp-client"
    """Client display name sent during RFC 7591 Dynamic Client Registration."""
    client_id: str | None = None
    """Optional static client identifier or HTTPS CIMD URL."""
    client_secret: str | None = None
    """Optional confidential client secret for token endpoint authentication."""
    scopes: tuple[str, ...] = ()
    """Default OAuth scopes requested during authorization."""
    use_cimd: bool = False
    """Treat an HTTPS `client_id` URL as a Client ID Metadata Document and skip DCR."""
    token_skew_seconds: float = _DEFAULT_TOKEN_SKEW_SECONDS
    """Early refresh window in seconds before token expiry."""
    token_ttl_seconds: int = _DEFAULT_TOKEN_TTL_SECONDS
    """Fallback `Store` TTL in seconds when the server omits `expires_in`."""
    registration_ttl_seconds: int = _DEFAULT_REGISTRATION_TTL_SECONDS
    """`Store` TTL in seconds for cached DCR client registrations."""
    url_policy: OutboundURLPolicy = msgspec.field(default_factory=_default_url_policy)
    """Outbound URL and SSRF policy applied to discovery, DCR, and token endpoints."""
    timeout: float = _DEFAULT_TIMEOUT_SECONDS
    """Positive finite HTTP timeout in seconds for OAuth metadata and token calls."""
    resource_url: str | None = None
    """Optional canonical MCP resource URL pinning token storage and RFC 8707 `resource` across multi-endpoint transports."""

    def __post_init__(self) -> "None":
        """Validate configuration bounds, URL policy type, and redirect URI syntax."""
        _validate_redirect_uri(self.redirect_uri)
        if not isinstance(self.client_name, str) or not self.client_name.strip():
            msg = "client_name must be a non-empty string"
            raise ValueError(msg)
        _validate_non_negative_finite(self.token_skew_seconds, field_name="token_skew_seconds")
        _validate_positive_int(self.token_ttl_seconds, field_name="token_ttl_seconds")
        _validate_positive_int(self.registration_ttl_seconds, field_name="registration_ttl_seconds")
        _validate_positive_finite(self.timeout, field_name="timeout")
        if self.resource_url is not None:
            if (
                not isinstance(self.resource_url, str)
                or not self.resource_url.strip()
                or _has_control_or_whitespace(self.resource_url)
            ):
                msg = "resource_url must be a non-empty HTTP or HTTPS URL without whitespace or control characters"
                raise ValueError(msg)
            parsed_resource = urllib.parse.urlsplit(self.resource_url)
            if (
                parsed_resource.scheme.lower() not in {"http", "https"}
                or not parsed_resource.netloc
                or not parsed_resource.hostname
            ):
                msg = f"resource_url must be an absolute HTTP or HTTPS URL: {self.resource_url!r}"
                raise ValueError(msg)
        raw_policy: Any = self.url_policy
        if not isinstance(raw_policy, OutboundURLPolicy):
            msg = f"url_policy must be an OutboundURLPolicy instance, got {type(raw_policy).__name__}"
            raise TypeError(msg)

    def __repr__(self) -> "str":
        """Return a representation with `client_secret` redacted."""
        secret_repr = "'***'" if self.client_secret is not None else "None"
        return (
            f"OAuthClientConfig(redirect_uri={self.redirect_uri!r}, client_name={self.client_name!r}, "
            f"client_id={self.client_id!r}, client_secret={secret_repr}, scopes={self.scopes!r}, "
            f"use_cimd={self.use_cimd!r}, token_skew_seconds={self.token_skew_seconds!r}, "
            f"token_ttl_seconds={self.token_ttl_seconds!r}, "
            f"registration_ttl_seconds={self.registration_ttl_seconds!r}, "
            f"url_policy={self.url_policy!r}, timeout={self.timeout!r}, "
            f"resource_url={self.resource_url!r})"
        )


class _OAuthServerMetadata(msgspec.Struct, frozen=True, kw_only=True):
    """Normalized Authorization Server discovery metadata."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    token_endpoint_auth_methods_supported: tuple[str, ...] = ()
    authorization_response_iss_parameter_supported: bool = False


class _ClientCredentials(msgspec.Struct, frozen=True, kw_only=True):
    """Resolved OAuth client identifier, optional secret, and token endpoint auth method."""

    client_id: str
    client_secret: str | None = None
    token_endpoint_auth_method: str = _AUTH_METHOD_NONE


def _skip_ws(text: "str", pos: "int") -> "int":
    """Advance `pos` past ASCII spaces and horizontal tabs."""
    length = len(text)
    while pos < length and text[pos] in {" ", "\t"}:
        pos += 1
    return pos


def _scan_token(text: "str", pos: "int") -> "tuple[str, int]":
    """Scan an RFC 9110 token starting at `pos`."""
    start = pos
    length = len(text)
    while pos < length and text[pos] in _RFC9110_TCHARS:
        pos += 1
    return text[start:pos], pos


def _scan_quoted_string(text: "str", pos: "int") -> "tuple[str, int]":
    """Scan an RFC 9110 quoted string starting at the opening double quote."""
    pos += 1
    length = len(text)
    chars: list[str] = []
    while pos < length:
        ch = text[pos]
        if ch == "\\" and pos + 1 < length:
            chars.append(text[pos + 1])
            pos += 2
            continue
        if ch == '"':
            pos += 1
            break
        chars.append(ch)
        pos += 1
    return "".join(chars), pos


def _skip_token68_tail(text: "str", pos: "int") -> "int":
    """Advance past remaining token68 characters and trailing `=` padding until whitespace or comma."""
    length = len(text)
    while pos < length and (text[pos] in _RFC9110_TCHARS or text[pos] in _TOKEN68_EXTRA_CHARS or text[pos] == "="):
        pos += 1
    return pos


def _parse_auth_param_value(text: "str", eq_pos: "int") -> "tuple[str, int] | None":
    """Parse an RFC 9110 `auth-param` value after `=`, returning `None` for token68 `=` padding."""
    val_pos = _skip_ws(text, eq_pos + 1)
    if val_pos >= len(text) or text[val_pos] in {",", "="}:
        return None
    if text[val_pos] == '"':
        return _scan_quoted_string(text, val_pos)
    token_val, next_pos = _scan_token(text, val_pos)
    if not token_val:
        return None
    return token_val, next_pos


def parse_www_authenticate_bearer(header_value: "str") -> "dict[str, str]":
    """Parse `Bearer` challenge parameters from an RFC 9110 `WWW-Authenticate` header.

    Supports multi-challenge headers, case-insensitive `Bearer` scheme and parameter
    names, unquoted token values, and quoted strings with backslash-escaped characters.

    Args:
        header_value: Raw `WWW-Authenticate` HTTP header value.

    Returns:
        Dictionary mapping lowercase parameter names to unescaped string values for the
        matched `Bearer` challenge, or an empty dictionary if no `Bearer` challenge exists.
    """
    if not isinstance(header_value, str) or not header_value.strip():
        return {}

    challenges: list[tuple[str, dict[str, str]]] = []
    pos = 0
    length = len(header_value)
    just_saw_scheme = False

    while pos < length:
        pos = _skip_ws(header_value, pos)
        if pos >= length:
            break
        if header_value[pos] == ",":
            pos += 1
            just_saw_scheme = False
            continue

        word, after_word = _scan_token(header_value, pos)
        if not word:
            pos += 1
            continue

        if after_word < length and header_value[after_word] in _TOKEN68_EXTRA_CHARS:
            pos = _skip_token68_tail(header_value, after_word)
            just_saw_scheme = False
            continue

        after_ws = _skip_ws(header_value, after_word)
        if after_ws < length and header_value[after_ws] == "=":
            parsed_val = _parse_auth_param_value(header_value, after_ws)
            if parsed_val is None:
                pos = _skip_token68_tail(header_value, after_ws)
                just_saw_scheme = False
                continue
            value, pos = parsed_val
            if challenges:
                challenges[-1][1].setdefault(word.lower(), value)
            just_saw_scheme = False
            continue

        if just_saw_scheme and (after_ws >= length or header_value[after_ws] == ","):
            pos = after_ws
            just_saw_scheme = False
            continue

        challenges.append((word.lower(), {}))
        pos = after_ws
        just_saw_scheme = True

    merged: dict[str, str] = {}
    for scheme, params in challenges:
        if scheme == "bearer":
            for key, value in params.items():
                merged.setdefault(key, value)
    return merged


def generate_pkce_s256(length: "int" = _PKCE_DEFAULT_LENGTH) -> "tuple[str, str]":
    """Generate a cryptographic RFC 7636 PKCE `S256` `(code_verifier, code_challenge)` pair.

    Args:
        length: Desired `code_verifier` length between `43` and `128` inclusive.

    Returns:
        A `(code_verifier, code_challenge)` tuple using the `S256` Base64url transformation.

    Raises:
        ValueError: If `length` is boolean, not an integer, or outside `[43, 128]`.
    """
    if isinstance(length, bool) or not isinstance(length, int) or not (_PKCE_MIN_LENGTH <= length <= _PKCE_MAX_LENGTH):
        msg = f"PKCE verifier length must be an integer between {_PKCE_MIN_LENGTH} and {_PKCE_MAX_LENGTH}"
        raise ValueError(msg)
    verifier = "".join(secrets.choice(_PKCE_ALPHABET) for _ in range(length))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _canonical_resource_uri(url: "str") -> "str":
    """Return the RFC 8707 canonical resource URI (scheme, normalized host/port, and path)."""
    if not isinstance(url, str) or not url.strip():
        msg = "Resource URL must be a non-empty string"
        raise OAuthClientError(msg)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        msg = f"Invalid resource URL {url!r}: {exc}"
        raise OAuthClientError(msg) from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        msg = f"Resource URL must be an absolute HTTP or HTTPS URL: {url!r}"
        raise OAuthClientError(msg)
    try:
        port = parsed.port
    except ValueError as exc:
        msg = f"Invalid port in resource URL {url!r}: {exc}"
        raise OAuthClientError(msg) from exc
    hostname = parsed.hostname.lower()
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    is_default_port = (scheme == "https" and port == _HTTPS_DEFAULT_PORT) or (
        scheme == "http" and port == _HTTP_DEFAULT_PORT
    )
    netloc = host_display if port is None or is_default_port else f"{host_display}:{port}"
    return urllib.parse.urlunsplit((scheme, netloc, parsed.path, "", ""))


def _validate_cimd_client_id(client_id: "str | None", *, url_policy: "OutboundURLPolicy") -> "str":
    """Validate that a CIMD `client_id` is an HTTPS URL with a non-empty path passing `validate_outbound_url`."""
    if not isinstance(client_id, str) or not client_id:
        msg = "CIMD mode (use_cimd=True) requires an HTTPS client_id URL with a non-empty path"
        raise OAuthClientError(msg)
    cimd_policy = OutboundURLPolicy(
        require_host_allowlist=False,
        allow_insecure_http=False,
        allow_private_networks=url_policy.allow_private_networks,
    )
    validate_outbound_url(client_id, policy=cimd_policy)
    parsed = urllib.parse.urlsplit(client_id)
    if (
        not parsed.path
        or parsed.path == "/"
        or not parsed.path.strip("/")
        or any(segment in {".", ".."} for segment in parsed.path.split("/"))
    ):
        msg = f"CIMD client_id URL must include a non-empty normalized path component (not '/'): {client_id!r}"
        raise OAuthClientError(msg)
    return client_id


def _merge_scopes(*sources: "str | Sequence[str] | None") -> "str | None":
    """Deduplicate and join OAuth scope tokens from string and sequence sources in order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for source in sources:
        if source is None:
            continue
        items = source.split() if isinstance(source, str) else [part for entry in source for part in entry.split()]
        for token in items:
            if token and token not in seen:
                seen.add(token)
                ordered.append(token)
    return " ".join(ordered) if ordered else None


def _scopes_satisfied(granted_scope: "str | None", required_scopes: "Sequence[str] | None") -> "bool":
    """Return `True` when `granted_scope` contains every token in `required_scopes`."""
    if not required_scopes:
        return True
    required_set = {part for entry in required_scopes for part in entry.split() if part}
    if not required_set:
        return True
    if not granted_scope:
        return False
    granted_set = set(granted_scope.split())
    return required_set <= granted_set


def _extract_www_authenticate(response: "httpx2.Response") -> "str | None":
    """Extract and join all `WWW-Authenticate` header values from `response`."""
    values = response.headers.get_list("www-authenticate")
    if not values:
        return None
    return ", ".join(values)


def _single_query_param(params: "dict[str, list[str]]", key: "str") -> "str | None":
    """Return the single value for query parameter `key`, raising on duplicate values."""
    values = params.get(key)
    if not values:
        return None
    if len(values) != 1:
        msg = f"OAuth callback URL contains duplicate {key!r} parameters"
        raise OAuthClientError(msg)
    return values[0]


def _extract_oauth_error_detail(response: "httpx2.Response") -> "str":
    """Extract OAuth JSON `error` and `error_description` fields for diagnostic error messages."""
    try:
        decoded = decode_json(response.content)
    except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
        return f"HTTP {response.status_code}"
    if isinstance(decoded, dict):
        error_code = decoded.get("error")
        description = decoded.get("error_description")
        if isinstance(error_code, str) and error_code:
            if isinstance(description, str) and description:
                return f"{error_code}: {description}"
            return error_code
    return f"HTTP {response.status_code}"


def _build_authorization_server_metadata_urls(issuer: "str") -> "list[str]":
    """Build RFC 8414 §3.1 path-insertion and OIDC Discovery fallback metadata URLs."""
    parsed = urllib.parse.urlsplit(issuer)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    raw_candidates = [
        f"{origin}/.well-known/oauth-authorization-server{path}",
        f"{origin}/.well-known/openid-configuration{path}",
        f"{issuer.rstrip('/')}/.well-known/openid-configuration",
    ]
    deduplicated: list[str] = []
    for candidate in raw_candidates:
        if candidate not in deduplicated:
            deduplicated.append(candidate)
    return deduplicated


def _is_valid_prm_resource(prm_resource: "str", server_key: "str") -> "bool":
    """Verify per RFC 9728 §3.3 that `prm_resource` matches `server_key` or is a same-origin path prefix."""
    if prm_resource == server_key:
        return True
    parsed_prm = urllib.parse.urlsplit(prm_resource)
    parsed_srv = urllib.parse.urlsplit(server_key)
    if (parsed_prm.scheme, parsed_prm.netloc) != (parsed_srv.scheme, parsed_srv.netloc):
        return False
    prm_path = parsed_prm.path
    srv_path = parsed_srv.path
    if prm_path in {"", "/"}:
        return True
    normalized_prefix = prm_path.rstrip("/") + "/"
    return srv_path == prm_path or srv_path.startswith(normalized_prefix)


def _build_protected_resource_metadata_urls(canonical_resource: "str") -> "list[str]":
    """Build RFC 9728 well-known Protected Resource Metadata fallback URLs."""
    parsed = urllib.parse.urlsplit(canonical_resource)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-protected-resource{path}",
            f"{origin}/.well-known/oauth-protected-resource",
        ]
    return [f"{origin}/.well-known/oauth-protected-resource"]


class OAuthClientProvider(httpx2.Auth):
    """`httpx2.Auth` implementation handling RFC 9728 discovery, PKCE S256, DCR/CIMD, and refresh."""

    def __init__(
        self,
        config: "OAuthClientConfig | None" = None,
        *,
        storage: "OAuthTokenStorage | Store | None" = None,
        authorization_handler: "AuthorizationHandler | None" = None,
        http_client: "httpx2.AsyncClient | None" = None,
        transport: "httpx2.AsyncBaseTransport | None" = None,
    ) -> "None":
        """Initialize `OAuthClientProvider` with config, token storage, auth callback, and HTTP client options.

        Args:
            config: Optional `OAuthClientConfig`; defaults to HTTPS-only `OAuthClientConfig()`.
            storage: `OAuthTokenStorage`, raw Litestar `Store` (auto-wrapped in
                `LitestarStoreOAuthTokenStorage`), or `None` (defaulting to `MemoryOAuthTokenStorage`).
            authorization_handler: Async callback `(authorization_url) -> callback_url` invoked when
                interactive authorization is required.
            http_client: Optional caller-managed `httpx2.AsyncClient` for OAuth metadata and token calls
                (never closed by `close()`, mutually exclusive with `transport`).
            transport: Optional `httpx2.AsyncBaseTransport` used for internally owned OAuth HTTP calls
                (mutually exclusive with `http_client`).

        Raises:
            OAuthClientError: If `use_cimd=True` and `client_id` is missing or lacks a non-empty path.
            TypeError: If `config`, `storage`, or `authorization_handler` has an invalid type.
            URLPolicyError: If `use_cimd=True` and `client_id` fails HTTPS or SSRF URL validation.
            ValueError: If both `http_client` and `transport` are supplied.
        """
        effective_config = config if config is not None else OAuthClientConfig()
        raw_config: Any = effective_config
        if not isinstance(raw_config, OAuthClientConfig):
            msg = f"config must be an OAuthClientConfig instance, got {type(raw_config).__name__}"
            raise TypeError(msg)
        if http_client is not None and transport is not None:
            msg = "Cannot provide both 'http_client' and 'transport' to OAuthClientProvider"
            raise ValueError(msg)
        raw_handler: Any = authorization_handler
        if raw_handler is not None and not callable(raw_handler):
            msg = f"authorization_handler must be callable when provided, got {type(raw_handler).__name__}"
            raise TypeError(msg)

        raw_storage: Any = storage
        resolved_storage: OAuthTokenStorage
        if raw_storage is None:
            resolved_storage = MemoryOAuthTokenStorage()
        elif isinstance(raw_storage, OAuthTokenStorage):
            resolved_storage = raw_storage
        elif isinstance(raw_storage, Store):
            resolved_storage = LitestarStoreOAuthTokenStorage(raw_storage)
        else:
            msg = f"storage must be an OAuthTokenStorage, Litestar Store, or None, got {type(raw_storage).__name__}"
            raise TypeError(msg)

        if effective_config.use_cimd:
            _validate_cimd_client_id(effective_config.client_id, url_policy=effective_config.url_policy)

        self._config = effective_config
        self._storage: OAuthTokenStorage = resolved_storage
        self._authorization_handler = authorization_handler
        self._custom_http_client = http_client
        self._custom_transport = transport
        self._owned_http_client: httpx2.AsyncClient | None = None
        self._metadata_cache: dict[str, _OAuthServerMetadata] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def config(self) -> "OAuthClientConfig":
        """Return the immutable `OAuthClientConfig` bound to this provider."""
        return self._config

    @property
    def storage(self) -> "OAuthTokenStorage":
        """Return the resolved `OAuthTokenStorage` backend."""
        return self._storage

    async def __aenter__(self) -> "Self":
        """Enter async lifecycle context for `OAuthClientProvider`."""
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Exit async lifecycle context and close any locally owned HTTP client."""
        await self.close()

    async def close(self) -> "None":
        """Close any internally owned `httpx2.AsyncClient` without closing caller-provided clients."""
        owned = self._owned_http_client
        self._owned_http_client = None
        if owned is not None:
            with anyio.CancelScope(shield=True):
                await owned.aclose()

    def _lock_for(self, server_key: "str") -> "asyncio.Lock":
        """Return the per-`server_key` `asyncio.Lock` serializing refresh and re-authorization."""
        lock = self._locks.get(server_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server_key] = lock
        return lock

    async def _reject_redirect_response(self, response: "httpx2.Response") -> "None":
        """Refuse HTTP 3xx responses on OAuth discovery, DCR, and token calls."""
        if _HTTP_REDIRECT_MIN <= response.status_code < _HTTP_ERROR_MIN:
            location = response.headers.get("location", "")
            msg = f"OAuth client refused HTTP {response.status_code} redirect"
            if location:
                msg = f"{msg} to {location!r}"
            raise URLPolicyError(msg)

    def _get_http_client(self) -> "httpx2.AsyncClient":
        """Return the active `httpx2.AsyncClient` for outbound OAuth calls."""
        if self._custom_http_client is not None:
            return self._custom_http_client
        if self._owned_http_client is None:
            created: httpx2.AsyncClient = httpx2.AsyncClient(
                follow_redirects=False,
                timeout=self._config.timeout,
                transport=self._custom_transport,
                event_hooks={"response": [self._reject_redirect_response]},
            )
            self._owned_http_client = created
        return self._owned_http_client

    async def _validate_url(self, url: "str") -> "str":
        """Enforce `OutboundURLPolicy` synchronously and via live DNS when no custom transport/client is set."""
        validate_outbound_url(url, policy=self._config.url_policy)
        if self._custom_transport is None and self._custom_http_client is None:
            await resolve_and_validate_url(url, policy=self._config.url_policy)
        return url

    async def _send_oauth_request(
        self,
        method: "str",
        url: "str",
        *,
        headers: "dict[str, str] | None" = None,
        content: "bytes | None" = None,
        data: "dict[str, str] | None" = None,
    ) -> "httpx2.Response":
        """Validate `url` and dispatch a non-redirecting HTTP request for OAuth metadata or tokens."""
        await self._validate_url(url)
        client = self._get_http_client()
        try:
            response = await client.request(
                method,
                url,
                headers=headers,
                content=content,
                data=data,
                follow_redirects=False,
            )
        except URLPolicyError:
            raise
        except httpx2.HTTPError as exc:
            msg = f"OAuth {method} request to {url!r} failed: {exc}"
            raise OAuthClientError(msg) from exc
        await self._reject_redirect_response(response)
        return response

    def _decode_json_object(self, response: "httpx2.Response", *, context: "str") -> "dict[str, Any]":
        """Decode a JSON object payload from an OAuth HTTP response."""
        try:
            decoded = decode_json(response.content)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError) as exc:
            msg = f"Failed to decode JSON {context}: {exc}"
            raise OAuthClientError(msg) from exc
        if not isinstance(decoded, dict):
            msg = f"Expected JSON object for {context}"
            raise OAuthClientError(msg)
        return decoded

    async def _discover_protected_resource_metadata(
        self,
        canonical_resource: "str",
        *,
        resource_metadata_url: "str | None",
    ) -> "dict[str, Any]":
        """Fetch RFC 9728 Protected Resource Metadata via header URL or well-known fallbacks."""
        if resource_metadata_url is not None:
            response = await self._send_oauth_request(
                "GET",
                resource_metadata_url,
                headers={"Accept": "application/json"},
            )
            if response.status_code != HTTP_200_OK:
                msg = f"Protected Resource Metadata request to {resource_metadata_url!r} returned HTTP {response.status_code}"
                raise OAuthClientError(msg)
            return self._decode_json_object(response, context="Protected Resource Metadata")

        last_status: int | None = None
        for candidate_url in _build_protected_resource_metadata_urls(canonical_resource):
            response = await self._send_oauth_request(
                "GET",
                candidate_url,
                headers={"Accept": "application/json"},
            )
            if response.status_code == HTTP_200_OK:
                return self._decode_json_object(response, context="Protected Resource Metadata")
            last_status = response.status_code
            if response.status_code != HTTP_404_NOT_FOUND:
                break

        msg = (
            f"Failed to discover Protected Resource Metadata for {canonical_resource!r} "
            f"(last HTTP status: {last_status})"
        )
        raise OAuthClientError(msg)

    async def _discover_authorization_server_metadata(self, expected_issuer: "str") -> "_OAuthServerMetadata":
        """Discover RFC 8414 or OIDC Authorization Server metadata and verify exact `issuer` equality."""
        await self._validate_url(expected_issuer)
        last_status: int | None = None
        for candidate_url in _build_authorization_server_metadata_urls(expected_issuer):
            response = await self._send_oauth_request(
                "GET",
                candidate_url,
                headers={"Accept": "application/json"},
            )
            if response.status_code == HTTP_404_NOT_FOUND:
                last_status = response.status_code
                continue
            if response.status_code != HTTP_200_OK:
                msg = f"Authorization Server metadata request to {candidate_url!r} returned HTTP {response.status_code}"
                raise OAuthClientError(msg)

            payload = self._decode_json_object(response, context="Authorization Server metadata")
            returned_issuer = payload.get("issuer")
            if not isinstance(returned_issuer, str) or returned_issuer != expected_issuer:
                msg = (
                    f"Authorization Server metadata issuer mismatch: "
                    f"expected {expected_issuer!r}, got {returned_issuer!r}"
                )
                raise OAuthClientError(msg)

            auth_endpoint = payload.get("authorization_endpoint")
            token_endpoint = payload.get("token_endpoint")
            if not isinstance(auth_endpoint, str) or not auth_endpoint:
                msg = "Authorization Server metadata is missing 'authorization_endpoint'"
                raise OAuthClientError(msg)
            if not isinstance(token_endpoint, str) or not token_endpoint:
                msg = "Authorization Server metadata is missing 'token_endpoint'"
                raise OAuthClientError(msg)

            await self._validate_url(auth_endpoint)
            await self._validate_url(token_endpoint)

            pkce_methods = payload.get("code_challenge_methods_supported")
            if not isinstance(pkce_methods, list) or "S256" not in pkce_methods:
                msg = "Authorization Server does not advertise PKCE S256 support"
                raise OAuthClientError(msg)

            raw_reg = payload.get("registration_endpoint")
            registration_endpoint = raw_reg if isinstance(raw_reg, str) and raw_reg else None

            raw_auth_methods = payload.get("token_endpoint_auth_methods_supported")
            supported_methods = (
                tuple(method for method in raw_auth_methods if isinstance(method, str))
                if isinstance(raw_auth_methods, list)
                else ()
            )

            return _OAuthServerMetadata(
                issuer=returned_issuer,
                authorization_endpoint=auth_endpoint,
                token_endpoint=token_endpoint,
                registration_endpoint=registration_endpoint,
                token_endpoint_auth_methods_supported=supported_methods,
                authorization_response_iss_parameter_supported=bool(
                    payload.get("authorization_response_iss_parameter_supported", False)
                ),
            )

        msg = (
            f"Failed to discover Authorization Server metadata for issuer {expected_issuer!r} "
            f"(last HTTP status: {last_status})"
        )
        raise OAuthClientError(msg)

    async def _discover_metadata(
        self,
        server_key: "str",
        *,
        resource_metadata_url: "str | None",
    ) -> "_OAuthServerMetadata":
        """Resolve Authorization Server metadata for `server_key`, refreshing cache when challenge URL is supplied."""
        if resource_metadata_url is None and server_key in self._metadata_cache:
            return self._metadata_cache[server_key]

        prm = await self._discover_protected_resource_metadata(
            server_key,
            resource_metadata_url=resource_metadata_url,
        )
        raw_resource = prm.get("resource")
        if not isinstance(raw_resource, str) or not raw_resource.strip():
            msg = "Protected Resource Metadata is missing a valid 'resource' identifier"
            raise OAuthClientError(msg)
        prm_resource = _canonical_resource_uri(raw_resource)
        if not _is_valid_prm_resource(prm_resource, server_key):
            msg = (
                f"Protected Resource Metadata 'resource' {prm_resource!r} does not match target resource {server_key!r}"
            )
            raise OAuthClientError(msg)
        raw_servers = prm.get("authorization_servers")
        if not isinstance(raw_servers, list) or not raw_servers:
            msg = "Protected Resource Metadata does not advertise any authorization_servers"
            raise OAuthClientError(msg)
        issuer = raw_servers[0]
        if not isinstance(issuer, str) or not issuer.strip():
            msg = "Protected Resource Metadata contains an invalid authorization_servers entry"
            raise OAuthClientError(msg)

        metadata = await self._discover_authorization_server_metadata(issuer)
        self._metadata_cache[server_key] = metadata
        return metadata

    def _select_confidential_auth_method(self, metadata: "_OAuthServerMetadata") -> "str":
        """Choose `client_secret_basic` or `client_secret_post` according to server metadata."""
        supported = metadata.token_endpoint_auth_methods_supported
        if not supported or _AUTH_METHOD_BASIC in supported:
            return _AUTH_METHOD_BASIC
        if _AUTH_METHOD_POST in supported:
            return _AUTH_METHOD_POST
        return _AUTH_METHOD_BASIC

    def _credentials_from_registration(
        self,
        registration: "Mapping[str, Any]",
        metadata: "_OAuthServerMetadata",
    ) -> "_ClientCredentials | None":
        """Extract non-expired `_ClientCredentials` from cached or newly issued DCR metadata."""
        client_id = registration.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            return None
        expires_at = registration.get("client_secret_expires_at")
        if (
            isinstance(expires_at, (int, float))
            and not isinstance(expires_at, bool)
            and expires_at > 0
            and time.time() >= float(expires_at)
        ):
            return None
        raw_secret = registration.get("client_secret")
        client_secret = raw_secret if isinstance(raw_secret, str) and raw_secret else self._config.client_secret
        raw_method = registration.get("token_endpoint_auth_method")
        if isinstance(raw_method, str) and raw_method in {_AUTH_METHOD_NONE, _AUTH_METHOD_BASIC, _AUTH_METHOD_POST}:
            auth_method = raw_method
        elif client_secret is not None:
            auth_method = self._select_confidential_auth_method(metadata)
        else:
            auth_method = _AUTH_METHOD_NONE
        return _ClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=auth_method,
        )

    async def _resolve_client_credentials(
        self,
        server_key: "str",
        metadata: "_OAuthServerMetadata",
    ) -> "_ClientCredentials":
        """Resolve OAuth client credentials using CIMD, static config, cached DCR, or fresh RFC 7591 DCR."""
        if self._config.use_cimd:
            cimd_id = _validate_cimd_client_id(self._config.client_id, url_policy=self._config.url_policy)
            auth_method = (
                self._select_confidential_auth_method(metadata)
                if self._config.client_secret is not None
                else _AUTH_METHOD_NONE
            )
            return _ClientCredentials(
                client_id=cimd_id,
                client_secret=self._config.client_secret,
                token_endpoint_auth_method=auth_method,
            )

        if self._config.client_id is not None and self._config.client_id:
            auth_method = (
                self._select_confidential_auth_method(metadata)
                if self._config.client_secret is not None
                else _AUTH_METHOD_NONE
            )
            return _ClientCredentials(
                client_id=self._config.client_id,
                client_secret=self._config.client_secret,
                token_endpoint_auth_method=auth_method,
            )

        cached_registration = await self._storage.get_client_registration(server_key)
        if cached_registration is not None:
            cached_credentials = self._credentials_from_registration(cached_registration, metadata)
            if cached_credentials is not None:
                return cached_credentials

        if metadata.registration_endpoint is None:
            msg = "Authorization Server does not advertise registration_endpoint and no client_id is configured"
            raise OAuthClientError(msg)

        dcr_payload: dict[str, Any] = {
            "client_name": self._config.client_name,
            "redirect_uris": [self._config.redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": _AUTH_METHOD_NONE,
        }
        response = await self._send_oauth_request(
            "POST",
            metadata.registration_endpoint,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            content=encode_json(dcr_payload),
        )
        if response.status_code not in {HTTP_200_OK, HTTP_201_CREATED}:
            detail = _extract_oauth_error_detail(response)
            msg = f"Dynamic Client Registration failed ({detail})"
            raise OAuthClientError(msg)

        registration = self._decode_json_object(response, context="Dynamic Client Registration response")
        credentials = self._credentials_from_registration(registration, metadata)
        if credentials is None:
            msg = "Dynamic Client Registration response is missing a valid 'client_id'"
            raise OAuthClientError(msg)

        await self._storage.set_client_registration(
            server_key,
            registration,
            expires_in=self._config.registration_ttl_seconds,
        )
        return credentials

    def _build_token_request_parts(
        self,
        credentials: "_ClientCredentials",
        form_data: "dict[str, str]",
    ) -> "tuple[dict[str, str], dict[str, str]]":
        """Build headers and form body applying confidential or public PKCE client authentication."""
        headers: dict[str, str] = {"Accept": "application/json"}
        body = dict(form_data)
        if credentials.client_secret is not None and credentials.token_endpoint_auth_method == _AUTH_METHOD_BASIC:
            encoded_id = urllib.parse.quote(credentials.client_id, safe="")
            encoded_secret = urllib.parse.quote(credentials.client_secret, safe="")
            encoded_pair = base64.b64encode(f"{encoded_id}:{encoded_secret}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {encoded_pair}"
        elif credentials.client_secret is not None and credentials.token_endpoint_auth_method == _AUTH_METHOD_POST:
            body["client_id"] = credentials.client_id
            body["client_secret"] = credentials.client_secret
        else:
            body["client_id"] = credentials.client_id
        return headers, body

    def _parse_token_response(
        self,
        response: "httpx2.Response",
        *,
        fallback_refresh_token: "str | None",
        fallback_scope: "str | None",
    ) -> "tuple[OAuthTokenSet, int]":
        """Parse an OAuth token endpoint JSON response into `(OAuthTokenSet, store_ttl)`."""
        if response.status_code != HTTP_200_OK:
            detail = _extract_oauth_error_detail(response)
            msg = f"OAuth token endpoint returned error ({detail})"
            raise OAuthClientError(msg)

        payload = self._decode_json_object(response, context="OAuth token response")
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token or _has_control_or_whitespace(access_token):
            msg = "OAuth token response is missing a valid non-empty 'access_token'"
            raise OAuthClientError(msg)

        if "token_type" in payload and payload["token_type"] is not None:
            raw_type = payload["token_type"]
            if not isinstance(raw_type, str) or raw_type.lower() != "bearer":
                msg = f"Unsupported OAuth token_type {raw_type!r}: expected 'Bearer'"
                raise OAuthClientError(msg)
            token_type = raw_type
        else:
            token_type = _AUTH_SCHEME_BEARER

        raw_refresh = payload.get("refresh_token")
        refresh_token = raw_refresh if isinstance(raw_refresh, str) and raw_refresh else fallback_refresh_token

        raw_scope = payload.get("scope")
        scope = raw_scope if isinstance(raw_scope, str) and raw_scope.strip() else fallback_scope

        raw_expires_in = payload.get("expires_in")
        expires_at: float | None = None
        if (
            isinstance(raw_expires_in, (int, float))
            and not isinstance(raw_expires_in, bool)
            and math.isfinite(raw_expires_in)
            and raw_expires_in > 0
        ):
            expires_at = time.time() + float(raw_expires_in)
            expires_in_int = max(1, math.ceil(float(raw_expires_in)))
            store_ttl = (
                max(self._config.token_ttl_seconds, expires_in_int) if refresh_token is not None else expires_in_int
            )
        else:
            store_ttl = self._config.token_ttl_seconds

        token_set = OAuthTokenSet(
            access_token=access_token,
            token_type=token_type,
            expires_at=expires_at,
            refresh_token=refresh_token,
            scope=scope,
        )
        return token_set, store_ttl

    async def _refresh_tokens(
        self,
        server_key: "str",
        metadata: "_OAuthServerMetadata",
        credentials: "_ClientCredentials",
        existing_tokens: "OAuthTokenSet",
        *,
        scope_str: "str | None",
    ) -> "OAuthTokenSet":
        """Exchange a stored refresh token at `token_endpoint` and persist rotated tokens."""
        refresh_token = existing_tokens.refresh_token
        if not refresh_token:
            msg = "Cannot refresh OAuth tokens without a refresh_token"
            raise OAuthClientError(msg)

        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "resource": server_key,
        }
        if scope_str:
            form_data["scope"] = scope_str

        headers, body = self._build_token_request_parts(credentials, form_data)
        response = await self._send_oauth_request(
            "POST",
            metadata.token_endpoint,
            headers=headers,
            data=body,
        )
        new_tokens, store_ttl = self._parse_token_response(
            response,
            fallback_refresh_token=refresh_token,
            fallback_scope=existing_tokens.scope or scope_str,
        )
        await self._storage.set_tokens(server_key, new_tokens, expires_in=store_ttl)
        return new_tokens

    def _build_authorization_url(
        self,
        server_key: "str",
        metadata: "_OAuthServerMetadata",
        credentials: "_ClientCredentials",
        *,
        scope_str: "str | None",
    ) -> "tuple[str, str, str]":
        """Build a PKCE S256 authorization URL after rejecting colliding reserved query params."""
        code_verifier, code_challenge = generate_pkce_s256()
        state = secrets.token_urlsafe(_STATE_ENTROPY_BYTES)
        auth_params: list[tuple[str, str]] = [
            ("response_type", "code"),
            ("client_id", credentials.client_id),
            ("redirect_uri", self._config.redirect_uri),
            ("code_challenge", code_challenge),
            ("code_challenge_method", "S256"),
            ("state", state),
            ("resource", server_key),
        ]
        if scope_str:
            auth_params.append(("scope", scope_str))

        parsed_auth = urllib.parse.urlsplit(metadata.authorization_endpoint)
        existing_query = urllib.parse.parse_qsl(parsed_auth.query, keep_blank_values=True)
        for existing_key, _ in existing_query:
            if existing_key.lower() in _RESERVED_AUTHORIZE_PARAMS:
                msg = (
                    f"Authorization Server authorization_endpoint must not contain reserved OAuth query "
                    f"parameter {existing_key!r}"
                )
                raise OAuthClientError(msg)
        merged_query = urllib.parse.urlencode([*existing_query, *auth_params])
        authorization_url = urllib.parse.urlunsplit(
            (parsed_auth.scheme, parsed_auth.netloc, parsed_auth.path, merged_query, "")
        )
        return authorization_url, code_verifier, state

    def _validate_callback_code(
        self,
        callback_url: "str",
        *,
        expected_state: "str",
        metadata: "_OAuthServerMetadata",
    ) -> "str":
        """Validate callback redirect origin/path, fragment absence, state, RFC 9207 `iss`, and `code`."""
        if not isinstance(callback_url, str) or not callback_url.strip():
            msg = "authorization_handler must return a non-empty callback URL string"
            raise OAuthClientError(msg)
        if "#" in callback_url:
            msg = "OAuth callback URL must not contain a URI fragment"
            raise OAuthClientError(msg)
        parsed_callback = urllib.parse.urlsplit(callback_url)
        if parsed_callback.fragment:
            msg = "OAuth callback URL must not contain a URI fragment"
            raise OAuthClientError(msg)
        parsed_redirect = urllib.parse.urlsplit(self._config.redirect_uri)
        if (
            parsed_callback.scheme.lower(),
            parsed_callback.netloc.lower(),
            parsed_callback.path,
        ) != (
            parsed_redirect.scheme.lower(),
            parsed_redirect.netloc.lower(),
            parsed_redirect.path,
        ):
            msg = "OAuth callback URL does not match configured redirect_uri"
            raise OAuthClientError(msg)
        cb_params = urllib.parse.parse_qs(parsed_callback.query, keep_blank_values=True)

        callback_error = _single_query_param(cb_params, "error")
        if callback_error is not None:
            error_description = _single_query_param(cb_params, "error_description")
            detail = f"{callback_error}: {error_description}" if error_description else callback_error
            msg = f"OAuth authorization callback returned error ({detail})"
            raise OAuthClientError(msg)

        returned_state = _single_query_param(cb_params, "state")
        if returned_state is None or not hmac.compare_digest(returned_state, expected_state):
            msg = "OAuth callback state parameter is missing or does not match"
            raise OAuthClientError(msg)

        returned_iss = _single_query_param(cb_params, "iss")
        if returned_iss is not None:
            if returned_iss != metadata.issuer:
                msg = f"OAuth callback issuer mismatch: expected {metadata.issuer!r}, got {returned_iss!r}"
                raise OAuthClientError(msg)
        elif metadata.authorization_response_iss_parameter_supported:
            msg = "OAuth callback URL is missing required RFC 9207 'iss' parameter"
            raise OAuthClientError(msg)

        code = _single_query_param(cb_params, "code")
        if not code:
            msg = "OAuth callback URL is missing authorization 'code' parameter"
            raise OAuthClientError(msg)
        return code

    async def _authorize_interactively(
        self,
        server_key: "str",
        metadata: "_OAuthServerMetadata",
        credentials: "_ClientCredentials",
        *,
        scope_str: "str | None",
    ) -> "OAuthTokenSet":
        """Execute PKCE S256 authorization via `authorization_handler`, verify state/iss, and exchange the code."""
        if self._authorization_handler is None:
            msg = "Interactive OAuth authorization requires an authorization_handler callback"
            raise OAuthClientError(msg)

        await self._validate_url(metadata.authorization_endpoint)
        authorization_url, code_verifier, state = self._build_authorization_url(
            server_key,
            metadata,
            credentials,
            scope_str=scope_str,
        )
        callback_url = await self._authorization_handler(authorization_url)
        code = self._validate_callback_code(callback_url, expected_state=state, metadata=metadata)

        form_data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._config.redirect_uri,
            "code_verifier": code_verifier,
            "resource": server_key,
        }
        headers, body = self._build_token_request_parts(credentials, form_data)
        response = await self._send_oauth_request(
            "POST",
            metadata.token_endpoint,
            headers=headers,
            data=body,
        )
        token_set, store_ttl = self._parse_token_response(
            response,
            fallback_refresh_token=None,
            fallback_scope=scope_str,
        )
        await self._storage.set_tokens(server_key, token_set, expires_in=store_ttl)
        return token_set

    async def _obtain_access_token(
        self,
        resource_url: "str",
        *,
        www_authenticate: "str | None",
        required_scopes: "Sequence[str] | None",
        force_refresh: "bool",
        force_reauthorize: "bool",
        failed_token: "str | None",
    ) -> "str":
        """Acquire, refresh, or interactively authorize a token under per-server double-checked locking."""
        server_key = _canonical_resource_uri(resource_url)
        bearer_params = parse_www_authenticate_bearer(www_authenticate) if www_authenticate else {}
        resource_metadata_url = bearer_params.get("resource_metadata") or None
        challenge_scope = bearer_params.get("scope") or None

        required_list: list[str] = []
        if required_scopes:
            required_list.extend(required_scopes)
        if challenge_scope:
            required_list.append(challenge_scope)

        if not force_refresh and not force_reauthorize:
            fast_tokens = await self._storage.get_tokens(server_key)
            if (
                fast_tokens is not None
                and not fast_tokens.is_expired(skew_seconds=self._config.token_skew_seconds)
                and _scopes_satisfied(fast_tokens.scope, required_list)
            ):
                return fast_tokens.access_token

        async with self._lock_for(server_key):
            tokens = await self._storage.get_tokens(server_key)
            if tokens is not None:
                token_usable = not tokens.is_expired(
                    skew_seconds=self._config.token_skew_seconds
                ) and _scopes_satisfied(tokens.scope, required_list)
                already_rotated = failed_token is not None and tokens.access_token != failed_token
                if (
                    token_usable
                    and (not force_refresh or already_rotated)
                    and (not force_reauthorize or already_rotated)
                ):
                    return tokens.access_token

            metadata = await self._discover_metadata(server_key, resource_metadata_url=resource_metadata_url)
            credentials = await self._resolve_client_credentials(server_key, metadata)

            can_refresh = (
                not force_reauthorize
                and tokens is not None
                and bool(tokens.refresh_token)
                and _scopes_satisfied(tokens.scope, required_list)
            )
            if can_refresh and tokens is not None:
                refresh_scope = _merge_scopes(tokens.scope, self._config.scopes, challenge_scope, required_scopes)
                try:
                    refreshed = await self._refresh_tokens(
                        server_key,
                        metadata,
                        credentials,
                        tokens,
                        scope_str=refresh_scope,
                    )
                except OAuthClientError:
                    await self._storage.delete_tokens(server_key)
                    if self._authorization_handler is None:
                        raise
                else:
                    return refreshed.access_token

            requested_scope = _merge_scopes(
                tokens.scope if tokens is not None else None,
                self._config.scopes,
                challenge_scope,
                required_scopes,
            )
            authorized = await self._authorize_interactively(
                server_key,
                metadata,
                credentials,
                scope_str=requested_scope,
            )
            return authorized.access_token

    async def get_access_token(
        self,
        resource_url: "str",
        *,
        www_authenticate: "str | None" = None,
        required_scopes: "Sequence[str] | None" = None,
        force_refresh: "bool" = False,
    ) -> "str":
        """Return a valid OAuth Bearer access token for `resource_url`, discovering or refreshing as needed.

        Args:
            resource_url: Target MCP server URL whose canonical URI keys token storage and RFC 8707 `resource`.
            www_authenticate: Optional `WWW-Authenticate` header value supplying `resource_metadata` or `scope`.
            required_scopes: Optional scopes required in addition to `config.scopes`.
            force_refresh: Force token refresh or re-authorization even if a non-expired cached token exists.

        Returns:
            Bearer access token string ready for an `Authorization` header.

        Raises:
            OAuthClientError: If discovery, registration, callback validation, or token exchange fails.
            URLPolicyError: If any discovery, registration, authorization, or token URL violates `url_policy`.
        """
        return await self._obtain_access_token(
            resource_url,
            www_authenticate=www_authenticate,
            required_scopes=required_scopes,
            force_refresh=force_refresh,
            force_reauthorize=False,
            failed_token=None,
        )

    async def async_auth_flow(
        self,
        request: "httpx2.Request",
    ) -> "AsyncGenerator[httpx2.Request, httpx2.Response]":
        """Attach Bearer tokens and retry at most once on HTTP `401` or `403 insufficient_scope`."""
        await request.aread()
        resource_url = self._config.resource_url if self._config.resource_url is not None else str(request.url)
        server_key = _canonical_resource_uri(resource_url)
        sent_token: str | None = None

        cached = await self._storage.get_tokens(server_key)
        if cached is not None:
            if cached.is_expired(skew_seconds=self._config.token_skew_seconds):
                sent_token = await self._obtain_access_token(
                    resource_url,
                    www_authenticate=None,
                    required_scopes=None,
                    force_refresh=False,
                    force_reauthorize=False,
                    failed_token=None,
                )
            else:
                sent_token = cached.access_token
            request.headers["Authorization"] = f"{_AUTH_SCHEME_BEARER} {sent_token}"

        response = yield request

        if response.status_code == HTTP_401_UNAUTHORIZED:
            await response.aread()
            www_auth = _extract_www_authenticate(response)
            fresh_token = await self._obtain_access_token(
                resource_url,
                www_authenticate=www_auth,
                required_scopes=None,
                force_refresh=sent_token is not None,
                force_reauthorize=False,
                failed_token=sent_token,
            )
            request.headers["Authorization"] = f"{_AUTH_SCHEME_BEARER} {fresh_token}"
            yield request
            return

        if response.status_code == HTTP_403_FORBIDDEN:
            www_auth = _extract_www_authenticate(response)
            bearer_params = parse_www_authenticate_bearer(www_auth) if www_auth else {}
            requested_scope_str = bearer_params.get("scope", "").strip()
            if bearer_params.get("error") == "insufficient_scope" and requested_scope_str:
                await response.aread()
                step_up_scopes = tuple(requested_scope_str.split())
                stepped_up_token = await self._obtain_access_token(
                    resource_url,
                    www_authenticate=www_auth,
                    required_scopes=step_up_scopes,
                    force_refresh=True,
                    force_reauthorize=True,
                    failed_token=sent_token,
                )
                request.headers["Authorization"] = f"{_AUTH_SCHEME_BEARER} {stepped_up_token}"
                yield request

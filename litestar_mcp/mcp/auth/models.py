"""OAuth 2.1 data models, RFC 9728 metadata configuration, and WWW-Authenticate helpers."""

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError

if TYPE_CHECKING:
    from typing import Protocol

    class _TokenVerifier(Protocol):
        async def verify_token(self, token: "str") -> "VerifiedToken | None": ...


__all__ = (
    "OAuthAuthConfig",
    "OAuthMetadataConfig",
    "ProtectedResourceMetadata",
    "TokenVerificationError",
    "VerifiedToken",
    "build_www_authenticate_header",
)

_CONTROL_CHAR_LIMIT = 32
_ASCII_DEL = 127
_DEFAULT_AUTH_ERROR = "invalid_token"
_HTTP_STATUS_UNAUTHORIZED = 401
_ALLOWED_METADATA_SCHEMES = frozenset({"https", "http"})


def _contains_control_chars(value: "str") -> "bool":
    return any(ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


def _is_loopback_host(hostname: "str") -> "bool":
    normalized = hostname.rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _validate_metadata_url(
    value: "object",
    *,
    field_name: "str",
    allow_insecure_http: "bool",
    allow_fragment: "bool" = False,
) -> "str":
    if not isinstance(value, str) or not value.strip():
        msg = f"{field_name} must be a non-empty URL string"
        raise ValueError(msg)
    if _contains_control_chars(value):
        msg = f"{field_name} must not contain control characters"
        raise ValueError(msg)
    cleaned = value.strip()
    if any(ch.isspace() for ch in cleaned):
        msg = f"{field_name} must not contain whitespace"
        raise ValueError(msg)
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_METADATA_SCHEMES:
        msg = f"{field_name} must use an https or http scheme, got {parsed.scheme!r}"
        raise ValueError(msg)
    if not parsed.netloc or not parsed.hostname:
        msg = f"{field_name} must include a valid host"
        raise ValueError(msg)
    port = parsed.port
    if port is not None and port <= 0:
        msg = f"{field_name} contains an invalid port: {port}"
        raise ValueError(msg)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        msg = f"{field_name} must not contain userinfo credentials"
        raise ValueError(msg)
    if not allow_fragment and (parsed.fragment or "#" in cleaned):
        msg = f"{field_name} must not contain a URI fragment"
        raise ValueError(msg)
    if scheme == "http" and not allow_insecure_http and not _is_loopback_host(parsed.hostname):
        msg = f"{field_name} must use https for non-loopback hosts unless allow_insecure_http=True"
        raise ValueError(msg)
    return cleaned


def _normalize_string_sequence(value: "object", *, field_name: "str") -> "tuple[str, ...]":
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        msg = f"{field_name} must be a sequence of non-empty strings"
        raise TypeError(msg)
    items: list[str] = []
    for raw_item in cast("Sequence[object]", value):
        if not isinstance(raw_item, str) or _contains_control_chars(raw_item):
            msg = f"{field_name} entries must be valid strings without control characters"
            raise ValueError(msg)
        cleaned = raw_item.strip()
        if not cleaned:
            msg = f"{field_name} entries must be non-empty strings"
            raise ValueError(msg)
        items.append(cleaned)
    return tuple(dict.fromkeys(items))


def _quote_header_value(value: "str", *, param_name: "str") -> "str":
    if "\r" in value or "\n" in value or "\x00" in value:
        msg = f"WWW-Authenticate parameter {param_name!r} must not contain CR, LF, or null bytes"
        raise ValueError(msg)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class TokenVerificationError(LitestarMCPError):
    """Raised when an inbound OAuth bearer token fails validation or scope checks."""

    error: str
    """RFC 6750 error code (`invalid_token`, `insufficient_scope`, or `invalid_request`)."""
    description: str
    """Human-readable failure detail safe for `WWW-Authenticate` error descriptions."""
    status_code: int
    """HTTP status code (`401` for authentication failures, `403` for missing scopes)."""
    required_scopes: tuple[str, ...]
    """Required OAuth scopes when `status_code == 403`."""

    def __init__(
        self,
        description: "str",
        *,
        error: "str" = _DEFAULT_AUTH_ERROR,
        status_code: "int" = _HTTP_STATUS_UNAUTHORIZED,
        required_scopes: "Sequence[str]" = (),
    ) -> "None":
        self.error = error
        self.description = description
        self.status_code = status_code
        self.required_scopes = _normalize_string_sequence(required_scopes, field_name="required_scopes")
        super().__init__(description)


class VerifiedToken(msgspec.Struct, frozen=True, kw_only=True):
    """Verified OAuth 2.1 bearer token principal and claims."""

    subject: str
    """Authenticated subject (`sub`) identifier."""
    client_id: str | None = None
    """OAuth client identifier (`client_id` or `azp`), when present."""
    scopes: tuple[str, ...] = ()
    """Granted OAuth scope strings."""
    issuer: str | None = None
    """Verified authorization server issuer (`iss`) URI."""
    audience: tuple[str, ...] = ()
    """Verified audience (`aud`) identifiers."""
    expires_at: int | None = None
    """Token expiration timestamp in Unix seconds, when present."""
    claims: dict[str, Any] = msgspec.field(default_factory=dict)
    """Raw verified claims dictionary attached to the principal."""

    def has_scopes(self, required: "Sequence[str]") -> "bool":
        """Return whether the token grants every scope listed in `required`.

        Args:
            required: Sequence of required OAuth scope strings.

        Returns:
            `True` when all required scopes are present in `self.scopes`.

        Raises:
            TypeError: If `required` is a bare string or bytes object.
        """
        if isinstance(required, (str, bytes)):
            msg = "required must be a sequence of scope strings, not a single string or bytes"
            raise TypeError(msg)
        granted = set(self.scopes)
        return all(scope in granted for scope in required)


class ProtectedResourceMetadata(msgspec.Struct, frozen=True, kw_only=True, omit_defaults=True):
    """RFC 9728 OAuth 2.0 Protected Resource Metadata document."""

    resource: str
    """Protected resource canonical identifier URI."""
    authorization_servers: tuple[str, ...]
    """Non-empty tuple of trusted OAuth 2.1 authorization server issuer URLs."""
    scopes_supported: tuple[str, ...] | None = None
    """Optional advertised OAuth scopes accepted by this resource."""
    bearer_methods_supported: tuple[str, ...] = ("header",)
    """Supported bearer transport methods; defaults to `("header",)` per OAuth 2.1."""
    resource_name: str | None = None
    """Optional human-readable display name for this protected resource."""
    resource_documentation: str | None = None
    """Optional URL to developer documentation for this protected resource."""
    jwks_uri: str | None = None
    """Optional JWKS URI associated with this protected resource."""

    def to_dict(self) -> "dict[str, Any]":
        """Serialize the protected resource metadata document to an RFC 9728 JSON mapping.

        Returns:
            Dictionary containing required fields, always emitting
            `"bearer_methods_supported"` as a list and omitting keys whose values are `None`.
        """
        payload: dict[str, Any] = {
            "resource": self.resource,
            "authorization_servers": list(self.authorization_servers),
            "bearer_methods_supported": list(self.bearer_methods_supported),
        }
        if self.scopes_supported is not None:
            payload["scopes_supported"] = list(self.scopes_supported)
        if self.resource_name is not None:
            payload["resource_name"] = self.resource_name
        if self.resource_documentation is not None:
            payload["resource_documentation"] = self.resource_documentation
        if self.jwks_uri is not None:
            payload["jwks_uri"] = self.jwks_uri
        return payload


@dataclass(frozen=True, slots=True, kw_only=True)
class OAuthMetadataConfig:
    """Configuration for RFC 9728 protected resource discovery and scope enforcement."""

    resource: str
    """Canonical protected resource identifier URI."""
    authorization_servers: "Sequence[str]"
    """Non-empty sequence of trusted OAuth 2.1 authorization server issuer URLs."""
    scopes_supported: "Sequence[str]" = ()
    """Optional advertised OAuth scopes accepted by this protected resource."""
    required_scopes: "Sequence[str]" = ()
    """OAuth scopes required on every authenticated request to the protected resource."""
    bearer_methods_supported: "Sequence[str]" = ("header",)
    """Supported bearer token transport methods; `"query"` is prohibited by OAuth 2.1."""
    resource_name: "str | None" = None
    """Optional human-readable display name for this protected resource."""
    resource_documentation: "str | None" = None
    """Optional URL to developer documentation for this protected resource."""
    jwks_uri: "str | None" = None
    """Optional JWKS URI associated with this protected resource."""
    allow_insecure_http: "bool" = False
    """Allow non-loopback `http://` URLs for local development or private testing."""

    def __post_init__(self) -> "None":
        normalized_resource = _validate_metadata_url(
            self.resource,
            field_name="resource",
            allow_insecure_http=self.allow_insecure_http,
            allow_fragment=False,
        )
        raw_servers = _normalize_string_sequence(self.authorization_servers, field_name="authorization_servers")
        if not raw_servers:
            msg = "authorization_servers must contain at least one authorization server URL"
            raise ValueError(msg)
        normalized_servers = tuple(
            dict.fromkeys(
                _validate_metadata_url(
                    server,
                    field_name="authorization_servers",
                    allow_insecure_http=self.allow_insecure_http,
                    allow_fragment=False,
                )
                for server in raw_servers
            )
        )
        normalized_scopes_supported = _normalize_string_sequence(
            self.scopes_supported,
            field_name="scopes_supported",
        )
        normalized_required_scopes = _normalize_string_sequence(
            self.required_scopes,
            field_name="required_scopes",
        )
        normalized_bearer_methods = _normalize_string_sequence(
            self.bearer_methods_supported,
            field_name="bearer_methods_supported",
        )
        if not normalized_bearer_methods:
            msg = "bearer_methods_supported must contain at least one bearer transport method"
            raise ValueError(msg)
        if any(method.lower() == "query" for method in normalized_bearer_methods):
            msg = 'bearer_methods_supported must not include "query" (prohibited by OAuth 2.1)'
            raise ValueError(msg)
        normalized_name: str | None = None
        if self.resource_name is not None:
            if not isinstance(self.resource_name, str) or _contains_control_chars(self.resource_name):
                msg = "resource_name must be a string without control characters"
                raise ValueError(msg)
            normalized_name = self.resource_name.strip()
            if not normalized_name:
                msg = "resource_name must be non-empty when provided"
                raise ValueError(msg)
        normalized_docs: str | None = None
        if self.resource_documentation is not None:
            normalized_docs = _validate_metadata_url(
                self.resource_documentation,
                field_name="resource_documentation",
                allow_insecure_http=self.allow_insecure_http,
                allow_fragment=True,
            )
        normalized_jwks: str | None = None
        if self.jwks_uri is not None:
            normalized_jwks = _validate_metadata_url(
                self.jwks_uri,
                field_name="jwks_uri",
                allow_insecure_http=self.allow_insecure_http,
                allow_fragment=False,
            )

        object.__setattr__(self, "resource", normalized_resource)
        object.__setattr__(self, "authorization_servers", normalized_servers)
        object.__setattr__(self, "scopes_supported", normalized_scopes_supported)
        object.__setattr__(self, "required_scopes", normalized_required_scopes)
        object.__setattr__(self, "bearer_methods_supported", normalized_bearer_methods)
        object.__setattr__(self, "resource_name", normalized_name)
        object.__setattr__(self, "resource_documentation", normalized_docs)
        object.__setattr__(self, "jwks_uri", normalized_jwks)

    def to_metadata(self) -> "ProtectedResourceMetadata":
        """Build an RFC 9728 `ProtectedResourceMetadata` document from this configuration.

        Returns:
            Immutable `ProtectedResourceMetadata` wire model.
        """
        scopes_tuple = tuple(self.scopes_supported)
        return ProtectedResourceMetadata(
            resource=self.resource,
            authorization_servers=tuple(self.authorization_servers),
            scopes_supported=scopes_tuple or None,
            bearer_methods_supported=tuple(self.bearer_methods_supported),
            resource_name=self.resource_name,
            resource_documentation=self.resource_documentation,
            jwks_uri=self.jwks_uri,
        )

    def metadata_url_for(self, base_path: "str" = "/mcp") -> "str":
        """Compute the RFC 9728 well-known protected resource metadata URL for `base_path`.

        Args:
            base_path: Mounted MCP endpoint path (for example `"/mcp"` or `"/"`).

        Returns:
            Canonical well-known metadata URL derived from `self.resource` and `base_path`.

        Raises:
            ValueError: If `base_path` contains control characters.
        """
        if _contains_control_chars(base_path):
            msg = "base_path must not contain control characters"
            raise ValueError(msg)
        parsed = urlsplit(self.resource)
        stripped = base_path.strip("/")
        clean_path = f"/{stripped}" if stripped else ""
        return f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource{clean_path}"


@dataclass(slots=True, kw_only=True)
class OAuthAuthConfig:
    """Top-level OAuth 2.1 resource server configuration attached to `MCPConfig.oauth`."""

    if TYPE_CHECKING:
        verifier: "_TokenVerifier"
        """Bearer token verifier validating inbound `Authorization` tokens."""
    else:
        verifier: "Any"
        """Bearer token verifier validating inbound `Authorization` tokens."""
    metadata: "OAuthMetadataConfig"
    """RFC 9728 protected resource metadata and required scope configuration."""
    proxy: "Any | None" = None
    """Optional `OAuthProxyConfig` enabling built-in DCR, CIMD, and upstream PKCE proxy endpoints."""
    realm: "str | None" = None
    """Optional RFC 6750 `realm` parameter included in `WWW-Authenticate` challenges."""
    advertise_root_metadata: "bool" = True
    """Whether to mount `GET /.well-known/oauth-protected-resource`."""
    advertise_scoped_metadata: "bool" = True
    """Whether to mount `GET /.well-known/oauth-protected-resource/{base_path}` when `base_path` is non-root."""


def build_www_authenticate_header(
    *,
    resource_metadata: "str",
    realm: "str | None" = None,
    error: "str | None" = None,
    error_description: "str | None" = None,
    scope: "Sequence[str] | None" = None,
) -> "str":
    """Format an RFC 6750 / RFC 9728 `WWW-Authenticate: Bearer ...` challenge header.

    Args:
        resource_metadata: RFC 9728 protected resource metadata URL.
        realm: Optional RFC 6750 protection realm.
        error: Optional RFC 6750 error code (for example `"invalid_token"` or `"insufficient_scope"`).
        error_description: Optional human-readable error description.
        scope: Optional sequence of required OAuth scopes.

    Returns:
        Formatted `Bearer ...` HTTP header value safe against header injection.

    Raises:
        ValueError: If `resource_metadata` is empty or any parameter contains CR, LF, or null bytes.
    """
    if not resource_metadata or not resource_metadata.strip():
        msg = "resource_metadata must be a non-empty URL string"
        raise ValueError(msg)
    quoted_metadata = _quote_header_value(resource_metadata, param_name="resource_metadata")

    parts: list[str] = []
    if realm is not None:
        quoted_realm = _quote_header_value(realm, param_name="realm")
        if realm:
            parts.append(f"realm={quoted_realm}")
    if error is not None:
        quoted_error = _quote_header_value(error, param_name="error")
        if error:
            parts.append(f"error={quoted_error}")
    if error_description is not None:
        quoted_description = _quote_header_value(error_description, param_name="error_description")
        if error_description:
            parts.append(f"error_description={quoted_description}")
    if scope is not None:
        raw_scopes: Sequence[str] = (scope,) if isinstance(scope, str) else scope
        checked_scopes: list[str] = []
        for item in raw_scopes:
            _quote_header_value(item, param_name="scope")
            if item.strip():
                checked_scopes.append(item.strip())
        if checked_scopes:
            quoted_scope = _quote_header_value(" ".join(checked_scopes), param_name="scope")
            parts.append(f"scope={quoted_scope}")
    parts.append(f"resource_metadata={quoted_metadata}")
    return f"Bearer {', '.join(parts)}"

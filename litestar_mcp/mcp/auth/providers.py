"""Upstream OAuth 2.1 and OIDC provider presets plus async OIDC discovery."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx2
from litestar.exceptions import SerializationException

from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.auth.security import _is_loopback_url, resolve_and_validate_url, validate_outbound_url

__all__ = (
    "TokenEndpointAuthMethod",
    "UpstreamOAuthProviderConfig",
    "discover_oidc_provider",
    "github_oauth_provider",
    "google_oauth_provider",
    "oidc_provider",
)

TokenEndpointAuthMethod = Literal["client_secret_post", "client_secret_basic", "none"]

_CONTROL_CHAR_LIMIT = 32
_ASCII_DEL = 127
_HTTP_STATUS_OK = 200
_DEFAULT_AUTH_METHOD: TokenEndpointAuthMethod = "client_secret_post"
_BASIC_AUTH_METHOD: TokenEndpointAuthMethod = "client_secret_basic"
_GOOGLE_ISSUER = "https://accounts.google.com"
_GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_EXCHANGE_ENDPOINT = "https://oauth2.googleapis.com/token"
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_REVOCATION_URL = "https://oauth2.googleapis.com/revoke"
_GITHUB_ISSUER = "https://github.com"
_GITHUB_AUTHORIZATION_URL = "https://github.com/login/oauth/authorize"
_GITHUB_EXCHANGE_ENDPOINT = "https://github.com/login/oauth/access_token"
_VALID_TOKEN_ENDPOINT_AUTH_METHODS: frozenset[str] = frozenset({"client_secret_post", "client_secret_basic", "none"})
_AUTH_METHOD_PREFERENCE: tuple[TokenEndpointAuthMethod, ...] = (
    "client_secret_basic",
    "client_secret_post",
    "none",
)
_DEFAULT_GOOGLE_SCOPES: tuple[str, ...] = ("openid", "email", "profile")
_DEFAULT_GITHUB_SCOPES: tuple[str, ...] = ("read:user", "user:email")
_DEFAULT_OIDC_SCOPES: tuple[str, ...] = ("openid", "profile", "email")


def _contains_control_chars(value: "str") -> "bool":
    return any(ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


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


def _copy_authorize_params(params: "object") -> "dict[str, str]":
    if not isinstance(params, Mapping):
        msg = "extra_authorize_params must be a mapping of string keys and values"
        raise TypeError(msg)
    copied: dict[str, str] = {}
    for raw_key, raw_value in cast("Mapping[object, object]", params).items():
        if not isinstance(raw_key, str) or _contains_control_chars(raw_key) or not raw_key.strip():
            msg = "extra_authorize_params keys must be non-empty strings without control characters"
            raise ValueError(msg)
        if not isinstance(raw_value, str) or _contains_control_chars(raw_value):
            msg = f"extra_authorize_params[{raw_key!r}] must be a string without control characters"
            raise ValueError(msg)
        copied[raw_key.strip()] = raw_value
    return copied


def _validate_provider_url(
    url: "str",
    *,
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
) -> "str":
    effective_private = allow_private_networks or (allow_insecure_http and _is_loopback_url(url))
    return validate_outbound_url(
        url,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=effective_private,
    )


def _validate_optional_url(
    url: "str | None",
    *,
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
) -> "str | None":
    if url is None:
        return None
    return _validate_provider_url(
        url,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class UpstreamOAuthProviderConfig:
    """Endpoints and protocol defaults for an upstream OAuth 2.1 or OIDC provider."""

    name: str
    """Logical provider identifier (for example `"google"`, `"github"`, or `"oidc"`)."""
    issuer: str
    """Expected upstream issuer URL."""
    authorization_endpoint: str
    """Upstream OAuth authorization endpoint URL."""
    token_endpoint: str
    """Upstream OAuth token endpoint URL."""
    jwks_uri: str | None = None
    """Optional upstream JWKS URL for JWT signature verification."""
    revocation_endpoint: str | None = None
    """Optional upstream token revocation endpoint URL."""
    introspection_endpoint: str | None = None
    """Optional upstream RFC 7662 token introspection endpoint URL."""
    scopes_supported: tuple[str, ...] = ()
    """Default or supported scopes advertised for this upstream provider."""
    token_endpoint_auth_method: TokenEndpointAuthMethod = _DEFAULT_AUTH_METHOD
    """Client authentication method sent to the upstream token endpoint."""
    extra_authorize_params: dict[str, str] = field(default_factory=dict)
    """Extra query parameters appended to upstream authorization redirects."""
    allow_insecure_http: bool = False
    """Permit loopback or development `http://` endpoint URLs when explicitly enabled."""
    allow_private_networks: bool = False
    """Permit private, loopback, or link-local IP targets when explicitly enabled."""

    def __post_init__(self) -> "None":
        if not isinstance(self.name, str) or _contains_control_chars(self.name) or not self.name.strip():
            msg = "name must be a non-empty string without control characters"
            raise ValueError(msg)
        if self.token_endpoint_auth_method not in _VALID_TOKEN_ENDPOINT_AUTH_METHODS:
            msg = f"Unsupported token_endpoint_auth_method: {self.token_endpoint_auth_method!r}"
            raise ValueError(msg)

        normalized_scopes = _normalize_string_sequence(self.scopes_supported, field_name="scopes_supported")
        copied_params = _copy_authorize_params(self.extra_authorize_params)

        normalized_issuer = _validate_provider_url(
            self.issuer,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )
        normalized_authorization = _validate_provider_url(
            self.authorization_endpoint,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )
        normalized_token = _validate_provider_url(
            self.token_endpoint,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )
        normalized_jwks = _validate_optional_url(
            self.jwks_uri,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )
        normalized_revocation = _validate_optional_url(
            self.revocation_endpoint,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )
        normalized_introspection = _validate_optional_url(
            self.introspection_endpoint,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks,
        )

        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "issuer", normalized_issuer)
        object.__setattr__(self, "authorization_endpoint", normalized_authorization)
        object.__setattr__(self, "token_endpoint", normalized_token)
        object.__setattr__(self, "jwks_uri", normalized_jwks)
        object.__setattr__(self, "revocation_endpoint", normalized_revocation)
        object.__setattr__(self, "introspection_endpoint", normalized_introspection)
        object.__setattr__(self, "scopes_supported", normalized_scopes)
        object.__setattr__(self, "extra_authorize_params", copied_params)


def google_oauth_provider(
    *,
    scopes: "Sequence[str]" = _DEFAULT_GOOGLE_SCOPES,
    access_type: "str" = "offline",
    prompt: "str | None" = "consent",
) -> "UpstreamOAuthProviderConfig":
    """Return a prebuilt Google OAuth 2.1 / OIDC upstream provider configuration.

    Args:
        scopes: Default OAuth scopes requested during authorization.
        access_type: Google `access_type` authorization parameter (defaults to `"offline"`).
        prompt: Optional Google `prompt` authorization parameter (defaults to `"consent"`).

    Returns:
        Configured `UpstreamOAuthProviderConfig` targeting Google's official OAuth endpoints.

    Raises:
        ValueError: If `access_type`, `prompt`, or `scopes` contain invalid values.
        TypeError: If `scopes` is not a sequence of strings.
    """
    if not isinstance(access_type, str) or _contains_control_chars(access_type) or not access_type.strip():
        msg = "access_type must be a non-empty string without control characters"
        raise ValueError(msg)
    extra_params: dict[str, str] = {"access_type": access_type.strip()}
    if prompt is not None:
        if not isinstance(prompt, str) or _contains_control_chars(prompt) or not prompt.strip():
            msg = "prompt must be a non-empty string without control characters when provided"
            raise ValueError(msg)
        extra_params["prompt"] = prompt.strip()

    normalized_scopes = _normalize_string_sequence(scopes, field_name="scopes")
    return UpstreamOAuthProviderConfig(
        name="google",
        issuer=_GOOGLE_ISSUER,
        authorization_endpoint=_GOOGLE_AUTHORIZATION_URL,
        token_endpoint=_GOOGLE_EXCHANGE_ENDPOINT,
        jwks_uri=_GOOGLE_JWKS_URL,
        revocation_endpoint=_GOOGLE_REVOCATION_URL,
        scopes_supported=normalized_scopes,
        token_endpoint_auth_method=_DEFAULT_AUTH_METHOD,
        extra_authorize_params=extra_params,
    )


def github_oauth_provider(
    *,
    scopes: "Sequence[str]" = _DEFAULT_GITHUB_SCOPES,
) -> "UpstreamOAuthProviderConfig":
    """Return a prebuilt GitHub OAuth upstream provider configuration.

    Args:
        scopes: Default GitHub OAuth scopes requested during authorization.

    Returns:
        Configured `UpstreamOAuthProviderConfig` targeting GitHub's official OAuth endpoints.

    Raises:
        ValueError: If `scopes` entries are invalid or empty.
        TypeError: If `scopes` is not a sequence of strings.
    """
    normalized_scopes = _normalize_string_sequence(scopes, field_name="scopes")
    return UpstreamOAuthProviderConfig(
        name="github",
        issuer=_GITHUB_ISSUER,
        authorization_endpoint=_GITHUB_AUTHORIZATION_URL,
        token_endpoint=_GITHUB_EXCHANGE_ENDPOINT,
        scopes_supported=normalized_scopes,
        token_endpoint_auth_method=_DEFAULT_AUTH_METHOD,
    )


def oidc_provider(
    *,
    issuer: "str",
    authorization_endpoint: "str",
    token_endpoint: "str",
    jwks_uri: "str | None" = None,
    revocation_endpoint: "str | None" = None,
    introspection_endpoint: "str | None" = None,
    scopes: "Sequence[str]" = _DEFAULT_OIDC_SCOPES,
    token_endpoint_auth_method: "TokenEndpointAuthMethod" = _BASIC_AUTH_METHOD,
    name: "str" = "oidc",
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
) -> "UpstreamOAuthProviderConfig":
    """Construct a generic OpenID Connect / OAuth 2.1 upstream provider configuration.

    Args:
        issuer: Expected upstream issuer URL.
        authorization_endpoint: Upstream OAuth authorization endpoint URL.
        token_endpoint: Upstream OAuth token endpoint URL.
        jwks_uri: Optional upstream JWKS URL for JWT signature verification.
        revocation_endpoint: Optional upstream token revocation endpoint URL.
        introspection_endpoint: Optional upstream RFC 7662 token introspection endpoint URL.
        scopes: Default OAuth scopes requested during authorization.
        token_endpoint_auth_method: Client authentication method sent to the token endpoint.
        name: Logical provider identifier.
        allow_insecure_http: Permit loopback or development `http://` URLs when `True`.
        allow_private_networks: Permit private, loopback, or link-local IP targets when `True`.

    Returns:
        Validated `UpstreamOAuthProviderConfig` instance.

    Raises:
        ValueError: If any URL, scope, provider name, or auth method fails validation.
        TypeError: If `scopes` is not a sequence of strings.
    """
    normalized_scopes = _normalize_string_sequence(scopes, field_name="scopes")
    return UpstreamOAuthProviderConfig(
        name=name,
        issuer=issuer,
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        jwks_uri=jwks_uri,
        revocation_endpoint=revocation_endpoint,
        introspection_endpoint=introspection_endpoint,
        scopes_supported=normalized_scopes,
        token_endpoint_auth_method=token_endpoint_auth_method,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )


async def _fetch_oidc_metadata(
    discovery_url: "str",
    *,
    timeout: "float",
    http_client: "httpx2.AsyncClient | None",
) -> "dict[str, Any]":
    headers = {"Accept": "application/json"}
    if http_client is not None:
        response = await http_client.get(
            discovery_url,
            headers=headers,
            follow_redirects=False,
            timeout=timeout,
        )
    else:
        async with httpx2.AsyncClient(follow_redirects=False, timeout=timeout) as raw_client:
            client: httpx2.AsyncClient = raw_client
            response = await client.get(
                discovery_url,
                headers=headers,
                follow_redirects=False,
                timeout=timeout,
            )

    if response.status_code != _HTTP_STATUS_OK:
        msg = f"OIDC discovery failed with HTTP status {response.status_code} from {discovery_url}"
        raise ValueError(msg)
    try:
        raw_metadata = decode_json(response.content)
    except (SerializationException, ValueError, TypeError) as exc:
        msg = "OIDC discovery response is not valid JSON"
        raise ValueError(msg) from exc
    if isinstance(raw_metadata, dict):
        return cast("dict[str, Any]", raw_metadata)
    msg = "OIDC discovery response must be a JSON object"
    raise ValueError(msg)


def _select_token_endpoint_auth_method(metadata: "dict[str, Any]") -> "TokenEndpointAuthMethod":
    raw_methods = metadata.get("token_endpoint_auth_methods_supported")
    if isinstance(raw_methods, Sequence) and not isinstance(raw_methods, (str, bytes)):
        supported = {item for item in cast("Sequence[object]", raw_methods) if isinstance(item, str)}
        for candidate in _AUTH_METHOD_PREFERENCE:
            if candidate in supported:
                return candidate
    return "client_secret_basic"


def _resolve_discovered_scopes(
    metadata: "dict[str, Any]",
    scopes: "Sequence[str] | None",
) -> "tuple[str, ...]":
    if scopes is not None:
        return _normalize_string_sequence(scopes, field_name="scopes")
    raw_scopes = metadata.get("scopes_supported")
    if isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, (str, bytes)) and raw_scopes:
        return _normalize_string_sequence(raw_scopes, field_name="scopes_supported")
    return _DEFAULT_OIDC_SCOPES


def _require_metadata_endpoint(
    metadata: "dict[str, Any]",
    *,
    field_name: "str",
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
) -> "str":
    value = metadata.get(field_name)
    if not isinstance(value, str) or not value.strip():
        msg = f"OIDC discovery metadata must include a non-empty string {field_name}"
        raise ValueError(msg)
    return validate_outbound_url(
        value,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )


def _optional_metadata_endpoint(
    metadata: "dict[str, Any]",
    *,
    field_name: "str",
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
) -> "str | None":
    value = metadata.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        msg = f"OIDC discovery metadata field {field_name!r} must be a non-empty string when present"
        raise ValueError(msg)
    return validate_outbound_url(
        value,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )


async def discover_oidc_provider(
    issuer: "str",
    *,
    name: "str" = "oidc",
    scopes: "Sequence[str] | None" = None,
    timeout: "float" = 10.0,
    allow_insecure_http: "bool" = False,
    allow_private_networks: "bool" = False,
    http_client: "httpx2.AsyncClient | None" = None,
) -> "UpstreamOAuthProviderConfig":
    """Discover an OpenID Connect provider via `{issuer}/.well-known/openid-configuration`.

    Args:
        issuer: Expected upstream issuer URL.
        name: Logical provider identifier assigned to the returned configuration.
        scopes: Optional explicit scope override replacing discovered `scopes_supported`.
        timeout: HTTP request timeout in seconds (must be positive and finite).
        allow_insecure_http: Permit `http://` discovery and endpoint URLs when `True`.
        allow_private_networks: Permit private, loopback, or link-local IP targets when `True`.
        http_client: Optional caller-managed `httpx2.AsyncClient` instance for HTTP transport.

    Returns:
        Validated `UpstreamOAuthProviderConfig` populated from the OIDC discovery document.

    Raises:
        ValueError: If `timeout`, `issuer`, SSRF resolution, HTTP status, JSON payload,
            issuer verification, or required endpoints fail validation.
        TypeError: If `scopes` is provided as a non-sequence or string.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        msg = f"timeout must be a positive finite number, got {timeout!r}"
        raise ValueError(msg)

    validated_issuer = validate_outbound_url(
        issuer,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    parsed_issuer = urlsplit(validated_issuer)
    if parsed_issuer.query or "?" in validated_issuer:
        msg = "OIDC issuer URL must not contain a query string"
        raise ValueError(msg)

    discovery_url = f"{validated_issuer.rstrip('/')}/.well-known/openid-configuration"
    await resolve_and_validate_url(
        discovery_url,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )

    metadata = await _fetch_oidc_metadata(
        discovery_url,
        timeout=float(timeout),
        http_client=http_client,
    )

    doc_issuer = metadata.get("issuer")
    if not isinstance(doc_issuer, str) or not doc_issuer.strip():
        msg = "OIDC discovery metadata must include a non-empty string issuer"
        raise ValueError(msg)
    if doc_issuer.rstrip("/") != validated_issuer.rstrip("/"):
        msg = f"OIDC discovery issuer mismatch: expected {validated_issuer!r}, got {doc_issuer!r}"
        raise ValueError(msg)

    authorization_endpoint = _require_metadata_endpoint(
        metadata,
        field_name="authorization_endpoint",
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    token_endpoint = _require_metadata_endpoint(
        metadata,
        field_name="token_endpoint",
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    jwks_uri = _optional_metadata_endpoint(
        metadata,
        field_name="jwks_uri",
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    revocation_endpoint = _optional_metadata_endpoint(
        metadata,
        field_name="revocation_endpoint",
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )
    introspection_endpoint = _optional_metadata_endpoint(
        metadata,
        field_name="introspection_endpoint",
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )

    resolved_scopes = _resolve_discovered_scopes(metadata, scopes)
    auth_method = _select_token_endpoint_auth_method(metadata)

    return UpstreamOAuthProviderConfig(
        name=name,
        issuer=doc_issuer,
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        jwks_uri=jwks_uri,
        revocation_endpoint=revocation_endpoint,
        introspection_endpoint=introspection_endpoint,
        scopes_supported=resolved_scopes,
        token_endpoint_auth_method=auth_method,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
    )

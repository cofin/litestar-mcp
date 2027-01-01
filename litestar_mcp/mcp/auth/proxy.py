"""OAuth 2.1 proxy service with RFC 8414 metadata, DCR, CIMD, and two-stage PKCE S256."""

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx2
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp._compat import create_default_memory_store
from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.auth.providers import TokenEndpointAuthMethod, UpstreamOAuthProviderConfig
from litestar_mcp.mcp.auth.security import (
    _is_loopback_url,
    generate_pkce_pair,
    resolve_and_validate_url,
    validate_outbound_url,
    validate_redirect_uri,
    verify_pkce_s256,
)

if TYPE_CHECKING:
    from litestar.stores.base import Store

__all__ = (
    "OAUTH_PROXY_STORE_NAME",
    "OAuthProxyConfig",
    "OAuthProxyError",
    "OAuthProxyService",
    "PendingAuthorization",
    "ProxyAuthCode",
    "RegisteredClient",
)

OAUTH_PROXY_STORE_NAME: str = "litestar_mcp_oauth"
"""Default Litestar `StoreRegistry` name used by `OAuthProxyService`."""

_CONTROL_CHAR_LIMIT = 32
_ASCII_DEL = 127
_HTTP_STATUS_OK = 200
_HTTP_STATUS_BAD_REQUEST = 400
_HTTP_STATUS_FORBIDDEN = 403
_HTTP_STATUS_BAD_GATEWAY = 502
_HTTP_STATUS_SERVER_ERROR_MIN = 500
_DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
_DEFAULT_DCR_AUTH_METHOD = "none"
_SUPPORTED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})
_SUPPORTED_RESPONSE_TYPES = frozenset({"code"})
_SUPPORTED_DCR_AUTH_METHODS = frozenset({_DEFAULT_DCR_AUTH_METHOD})
_PROTECTED_AUTHORIZE_PARAMS = frozenset(
    {
        "client_id",
        "redirect_uri",
        "response_type",
        "state",
        "code_challenge",
        "code_challenge_method",
    }
)


def _contains_control_chars(value: "str") -> "bool":
    return any(ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


def _contains_control_or_whitespace(value: "str") -> "bool":
    return any(ch.isspace() or ord(ch) < _CONTROL_CHAR_LIMIT or ord(ch) == _ASCII_DEL for ch in value)


def _validate_positive_int(value: "object", *, field_name: "str") -> "int":
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{field_name} must be a positive integer, got {value!r}"
        raise ValueError(msg)
    return value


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


def _append_query_params(url: "str", params: "Mapping[str, str]") -> "str":
    parsed = urlsplit(url)
    existing = parse_qsl(parsed.query, keep_blank_values=True)
    merged = [(key, value) for key, value in existing if key not in params]
    merged.extend(params.items())
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(merged), parsed.fragment))


def _raise_oauth_error(
    error: "str",
    description: "str",
    *,
    status_code: "int" = _HTTP_STATUS_BAD_REQUEST,
    cause: "BaseException | None" = None,
) -> "NoReturn":
    if cause is not None:
        raise OAuthProxyError(error, description, status_code=status_code) from cause
    raise OAuthProxyError(error, description, status_code=status_code)


class OAuthProxyError(LitestarMCPError):
    """Protocol-level OAuth 2.1 error returned by `OAuthProxyService`."""

    error: str
    """RFC 6749 / OAuth 2.1 error code string."""
    description: str
    """Human-readable error description safe for OAuth error responses."""
    status_code: int
    """HTTP status code associated with the OAuth error response."""

    def __init__(self, error: "str", description: "str", *, status_code: "int" = _HTTP_STATUS_BAD_REQUEST) -> "None":
        self.error = error
        self.description = description
        self.status_code = status_code
        super().__init__(description)

    def to_dict(self) -> "dict[str, str]":
        """Serialize the error into an RFC 6749 OAuth error JSON payload."""
        return {
            "error": self.error,
            "error_description": self.description,
        }


class RegisteredClient(msgspec.Struct, frozen=True, kw_only=True):
    """Persisted DCR or cached CIMD OAuth client registration."""

    client_id: str
    """Client identifier assigned via DCR or specified as a CIMD URL."""
    redirect_uris: tuple[str, ...]
    """Validated redirect URIs registered for this client."""
    client_name: str | None = None
    """Optional human-readable client application name."""
    grant_types: tuple[str, ...] = ("authorization_code",)
    """OAuth 2.1 grant types registered for this client."""
    response_types: tuple[str, ...] = ("code",)
    """OAuth 2.1 response types registered for this client."""
    token_endpoint_auth_method: str = _DEFAULT_DCR_AUTH_METHOD
    """Token endpoint authentication method for this client."""
    source: Literal["dcr", "cimd"] = "dcr"
    """Origin of the client registration (`"dcr"` or `"cimd"`)."""
    created_at: int = 0
    """Unix epoch timestamp when the client record was created or cached."""


class PendingAuthorization(msgspec.Struct, frozen=True, kw_only=True):
    """Single-use state for an in-flight two-stage PKCE S256 authorization transaction."""

    transaction_id: str
    """Opaque single-use upstream `state` transaction identifier."""
    client_id: str
    """Registered or CIMD client identifier initiating the authorization flow."""
    redirect_uri: str
    """Validated downstream client `redirect_uri`."""
    client_code_challenge: str
    """Client-supplied PKCE `S256` `code_challenge` bound to the proxy auth code."""
    client_state: str | None = None
    """Optional opaque `state` supplied by the downstream MCP client."""
    upstream_code_verifier: str
    """Proxy-generated PKCE `S256` `code_verifier` sent to the upstream provider."""
    scopes: tuple[str, ...] = ()
    """Scopes forwarded to the upstream authorization endpoint."""
    resource: str | None = None
    """Optional RFC 8707 `resource` indicator requested by the MCP client."""
    expires_at: float
    """Unix epoch timestamp after which this pending transaction expires."""


class ProxyAuthCode(msgspec.Struct, frozen=True, kw_only=True):
    """Single-use proxy authorization code bound to the client PKCE challenge."""

    code: str
    """Opaque single-use authorization code issued to the downstream MCP client."""
    client_id: str
    """Client identifier bound to this authorization code."""
    redirect_uri: str
    """Redirect URI bound to this authorization code."""
    client_code_challenge: str
    """Client PKCE `S256` `code_challenge` verified during token exchange."""
    upstream_token_response: dict[str, Any]
    """Token response JSON payload received from the upstream provider."""
    resource: str | None = None
    """Optional RFC 8707 `resource` indicator bound to the authorization request."""
    expires_at: float
    """Unix epoch timestamp after which this authorization code expires."""


class _ProxyRefreshToken(msgspec.Struct, frozen=True, kw_only=True):
    """Persisted binding between a proxy refresh token, downstream client, and upstream token."""

    client_id: str
    """Downstream OAuth client identifier bound to this refresh token."""
    upstream_refresh_token: str
    """Upstream provider refresh token exchanged during refresh."""
    resource: str | None = None
    """Optional RFC 8707 `resource` indicator bound to the original authorization."""


@dataclass(slots=True, kw_only=True)
class OAuthProxyConfig:
    """Configuration for the built-in OAuth 2.1 DCR/CIMD and PKCE proxy."""

    upstream: UpstreamOAuthProviderConfig
    """Upstream OAuth 2.1 / OIDC provider configuration."""
    upstream_client_id: str
    """Pre-registered client identifier for the upstream provider."""
    upstream_client_secret: str = field(repr=False)
    """Pre-registered client secret for the upstream provider."""
    base_url: str
    """Public base URL of this MCP server used for RFC 8414 metadata and callback URIs."""
    path_prefix: str = "/oauth"
    """Mount path prefix for OAuth proxy routes (for example `"/oauth"`)."""
    allowed_redirect_uris: "Sequence[str]" = ()
    """Explicitly allowlisted downstream client redirect URIs."""
    allowed_redirect_hosts: "Sequence[str]" = ()
    """Explicitly allowlisted hostnames for `https://` downstream client redirect URIs."""
    allow_loopback_redirects: "bool" = True
    """Permit RFC 8252 loopback `http://127.0.0.1`, `http://[::1]`, and `http://localhost` redirect URIs."""
    enable_dcr: "bool" = True
    """Enable RFC 7591 Dynamic Client Registration (`/register`)."""
    enable_cimd: "bool" = True
    """Enable HTTPS Client ID Metadata Document (CIMD) resolution."""
    store: "Store | None" = None
    """Optional Litestar `Store` instance for persisted proxy state."""
    state_ttl_seconds: "int" = 300
    """TTL in seconds for pending authorization transactions and single-use proxy auth codes."""
    client_ttl_seconds: "int" = 86_400
    """TTL in seconds for DCR client registrations and cached CIMD documents."""
    max_cimd_bytes: "int" = 65_536
    """Maximum response body size in bytes accepted when fetching a CIMD document."""
    allow_insecure_http: "bool" = False
    """Permit `http://` URLs for `base_url` and outbound checks when explicitly enabled."""
    allow_private_networks: "bool" = False
    """Permit private, loopback, or link-local IP targets for outbound CIMD and upstream HTTP requests."""
    http_client: "httpx2.AsyncClient | None" = None
    """Optional caller-managed `httpx2.AsyncClient` used for outbound CIMD and upstream HTTP requests."""

    def __post_init__(self) -> "None":
        raw_upstream: object = self.upstream
        if not isinstance(raw_upstream, UpstreamOAuthProviderConfig):
            msg = "upstream must be an UpstreamOAuthProviderConfig instance"
            raise TypeError(msg)
        if (
            not isinstance(self.upstream_client_id, str)
            or _contains_control_chars(self.upstream_client_id)
            or not self.upstream_client_id.strip()
        ):
            msg = "upstream_client_id must be a non-empty string without control characters"
            raise ValueError(msg)
        if not isinstance(self.upstream_client_secret, str) or _contains_control_chars(self.upstream_client_secret):
            msg = "upstream_client_secret must be a string without control characters"
            raise ValueError(msg)

        allow_loopback_http = (
            isinstance(self.base_url, str)
            and self.allow_insecure_http
            and _is_loopback_url(self.base_url)
            and urlsplit(self.base_url).scheme.lower() == "http"
        )
        validated_base_url = validate_outbound_url(
            self.base_url,
            allow_insecure_http=self.allow_insecure_http,
            allow_private_networks=self.allow_private_networks or allow_loopback_http,
        )
        parsed_base = urlsplit(validated_base_url)
        if parsed_base.query or "?" in validated_base_url:
            msg = "base_url must not contain a query string"
            raise ValueError(msg)

        if not isinstance(self.path_prefix, str) or _contains_control_or_whitespace(self.path_prefix):
            msg = "path_prefix must be a non-empty path string without whitespace or control characters"
            raise ValueError(msg)
        cleaned_prefix = self.path_prefix.strip()
        if not cleaned_prefix or "?" in cleaned_prefix or "#" in cleaned_prefix:
            msg = "path_prefix must be a non-empty path without query or fragment components"
            raise ValueError(msg)
        normalized_prefix = "/" + cleaned_prefix.strip("/")
        if normalized_prefix == "/":
            msg = "path_prefix must not be the root '/' path"
            raise ValueError(msg)

        _validate_positive_int(self.state_ttl_seconds, field_name="state_ttl_seconds")
        _validate_positive_int(self.client_ttl_seconds, field_name="client_ttl_seconds")
        _validate_positive_int(self.max_cimd_bytes, field_name="max_cimd_bytes")

        normalized_uris = _normalize_string_sequence(
            self.allowed_redirect_uris,
            field_name="allowed_redirect_uris",
        )
        normalized_hosts = _normalize_string_sequence(
            self.allowed_redirect_hosts,
            field_name="allowed_redirect_hosts",
        )
        if not self.allow_loopback_redirects and not normalized_uris and not normalized_hosts:
            msg = "allow_loopback_redirects=False requires non-empty allowed_redirect_uris or allowed_redirect_hosts"
            raise ValueError(msg)

        self.upstream_client_id = self.upstream_client_id.strip()
        self.base_url = validated_base_url.rstrip("/")
        self.path_prefix = normalized_prefix
        self.allowed_redirect_uris = normalized_uris
        self.allowed_redirect_hosts = normalized_hosts


class OAuthProxyService:
    """Litestar `Store`-backed OAuth 2.1 proxy implementing DCR, CIMD, and two-stage PKCE S256."""

    __slots__ = ("_config", "_http_client", "_lock", "_store")

    def __init__(self, config: "OAuthProxyConfig", *, store: "Store | None" = None) -> "None":
        self._config = config
        self._store: Store = (
            store
            if store is not None
            else (config.store if config.store is not None else create_default_memory_store())
        )
        self._http_client = config.http_client
        self._lock = asyncio.Lock()

    @property
    def config(self) -> "OAuthProxyConfig":
        """Return the proxy configuration bound to this service."""
        return self._config

    @property
    def store(self) -> "Store":
        """Return the Litestar `Store` instance used for persisted proxy state."""
        return self._store

    def authorization_server_metadata(self) -> "dict[str, Any]":
        """Build the RFC 8414 OAuth 2.0 Authorization Server Metadata document.

        Returns:
            RFC 8414 JSON dictionary advertising endpoints, grant types, PKCE support,
            and DCR / CIMD capabilities.
        """
        base = self._config.base_url.rstrip("/")
        prefix = self._config.path_prefix
        metadata: dict[str, Any] = {
            "issuer": base,
            "authorization_endpoint": f"{base}{prefix}/authorize",
            "token_endpoint": f"{base}{prefix}/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": [_DEFAULT_DCR_AUTH_METHOD],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": self._config.enable_cimd,
        }
        if self._config.enable_dcr:
            metadata["registration_endpoint"] = f"{base}{prefix}/register"
        if self._config.upstream.scopes_supported:
            metadata["scopes_supported"] = list(self._config.upstream.scopes_supported)
        return metadata

    async def register_client(self, payload: "Mapping[str, Any]") -> "dict[str, Any]":
        """Register an OAuth 2.1 client using RFC 7591 Dynamic Client Registration.

        Args:
            payload: JSON client registration metadata mapping.

        Returns:
            RFC 7591 client registration response dictionary containing the minted `client_id`.

        Raises:
            OAuthProxyError: If DCR is disabled or client metadata/redirect URIs fail validation.
        """
        if not self._config.enable_dcr:
            _raise_oauth_error(
                "access_denied",
                "Dynamic client registration is disabled",
                status_code=_HTTP_STATUS_FORBIDDEN,
            )
        if not isinstance(payload, Mapping):
            _raise_oauth_error("invalid_client_metadata", "Client registration payload must be a JSON object")

        validated_uris = self._validate_client_redirect_uris(payload.get("redirect_uris"))
        client_name = self._validate_optional_client_name(payload.get("client_name"))
        grant_types = self._validate_dcr_sequence(
            payload.get("grant_types"),
            field_name="grant_types",
            default=("authorization_code",),
            allowed=_SUPPORTED_GRANT_TYPES,
        )
        response_types = self._validate_dcr_sequence(
            payload.get("response_types"),
            field_name="response_types",
            default=("code",),
            allowed=_SUPPORTED_RESPONSE_TYPES,
        )
        auth_method = self._validate_dcr_auth_method(payload.get("token_endpoint_auth_method"))

        client_id = f"mcp_{secrets.token_urlsafe(24)}"
        created_at = int(time.time())
        record = RegisteredClient(
            client_id=client_id,
            redirect_uris=validated_uris,
            client_name=client_name,
            grant_types=grant_types,
            response_types=response_types,
            token_endpoint_auth_method=auth_method,
            source="dcr",
            created_at=created_at,
        )
        await self._store.set(
            self._client_key(client_id),
            encode_json(record),
            expires_in=self._config.client_ttl_seconds,
        )

        response: dict[str, Any] = {
            "client_id": record.client_id,
            "client_id_issued_at": record.created_at,
            "redirect_uris": list(record.redirect_uris),
            "grant_types": list(record.grant_types),
            "response_types": list(record.response_types),
            "token_endpoint_auth_method": record.token_endpoint_auth_method,
        }
        if record.client_name is not None:
            response["client_name"] = record.client_name
        return response

    async def resolve_client(self, client_id: "str") -> "RegisteredClient":
        """Resolve a DCR-registered client or fetch and cache an HTTPS CIMD client document.

        Args:
            client_id: Registered client identifier or CIMD HTTPS metadata document URL.

        Returns:
            Persisted or newly cached `RegisteredClient` record.

        Raises:
            OAuthProxyError: If the client is unknown, CIMD is disabled, SSRF checks fail,
                the document exceeds `max_cimd_bytes`, or metadata validation fails.
        """
        if not isinstance(client_id, str) or not client_id.strip() or _contains_control_chars(client_id):
            _raise_oauth_error("invalid_client", "client_id must be a non-empty string")

        cached = await self._load_client(client_id)
        if cached is not None:
            return cached

        if client_id.startswith(("https://", "http://")):
            if not self._config.enable_cimd:
                _raise_oauth_error("invalid_client", "Client ID Metadata Documents are disabled")
            return await self._fetch_and_cache_cimd(client_id)

        err = OAuthProxyError("invalid_client", f"Unknown OAuth client: {client_id!r}")
        raise err

    async def start_authorization(
        self,
        *,
        client_id: "str",
        redirect_uri: "str",
        response_type: "str",
        code_challenge: "str",
        code_challenge_method: "str",
        state: "str | None" = None,
        scope: "str | None" = None,
        resource: "str | None" = None,
    ) -> "str":
        """Validate a downstream authorization request and build the upstream redirect URL.

        Args:
            client_id: Registered or CIMD client identifier.
            redirect_uri: Client redirect URI matching one of `client.redirect_uris`.
            response_type: OAuth response type (must be `"code"`).
            code_challenge: Client PKCE `S256` code challenge.
            code_challenge_method: Client PKCE method (must be `"S256"`).
            state: Optional opaque client state preserved across callback.
            scope: Optional space-delimited scope string overriding upstream defaults.
            resource: Optional RFC 8707 resource URI.

        Returns:
            Upstream provider authorization redirect URL carrying a fresh PKCE `S256`
            challenge and opaque single-use `transaction_id` as `state`.

        Raises:
            OAuthProxyError: If the client, redirect URI, response type, or PKCE parameters
                fail validation.
        """
        client = await self.resolve_client(client_id)
        if "authorization_code" not in client.grant_types:
            _raise_oauth_error("unauthorized_client", "Client is not authorized for authorization_code grant")
        try:
            validate_redirect_uri(
                redirect_uri,
                allowed_redirect_uris=self._config.allowed_redirect_uris,
                allowed_redirect_hosts=self._config.allowed_redirect_hosts,
                allow_loopback_http=self._config.allow_loopback_redirects,
            )
        except (ValueError, TypeError) as exc:
            _raise_oauth_error("invalid_redirect_uri", str(exc), cause=exc)

        if redirect_uri not in client.redirect_uris:
            _raise_oauth_error("invalid_redirect_uri", "redirect_uri is not registered for this client")

        if response_type != "code":
            _raise_oauth_error("unsupported_response_type", 'Only response_type="code" is supported')

        if code_challenge_method != "S256":
            _raise_oauth_error("invalid_request", 'Only code_challenge_method="S256" is supported')

        if not isinstance(code_challenge, str) or not code_challenge or _contains_control_or_whitespace(code_challenge):
            _raise_oauth_error("invalid_request", "code_challenge must be a non-empty string")

        if state is not None and (not isinstance(state, str) or _contains_control_chars(state)):
            _raise_oauth_error("invalid_request", "state must not contain control characters")
        if resource is not None and (
            not isinstance(resource, str) or _contains_control_chars(resource) or not resource.strip()
        ):
            _raise_oauth_error("invalid_request", "resource must be a non-empty string without control characters")

        if isinstance(scope, str) and scope.strip():
            scopes = tuple(dict.fromkeys(scope.split()))
        else:
            scopes = self._config.upstream.scopes_supported

        upstream_verifier, upstream_challenge = generate_pkce_pair()
        transaction_id = secrets.token_urlsafe(32)
        pending = PendingAuthorization(
            transaction_id=transaction_id,
            client_id=client.client_id,
            redirect_uri=redirect_uri,
            client_code_challenge=code_challenge,
            client_state=state,
            upstream_code_verifier=upstream_verifier,
            scopes=scopes,
            resource=resource,
            expires_at=time.time() + self._config.state_ttl_seconds,
        )
        await self._store.set(
            self._txn_key(transaction_id),
            encode_json(pending),
            expires_in=self._config.state_ttl_seconds,
        )

        proxy_callback_url = f"{self._config.base_url.rstrip('/')}{self._config.path_prefix}/callback"
        authorize_params: dict[str, str] = {
            key: value
            for key, value in self._config.upstream.extra_authorize_params.items()
            if key not in _PROTECTED_AUTHORIZE_PARAMS
        }
        authorize_params["client_id"] = self._config.upstream_client_id
        authorize_params["redirect_uri"] = proxy_callback_url
        authorize_params["response_type"] = "code"
        authorize_params["state"] = transaction_id
        authorize_params["code_challenge"] = upstream_challenge
        authorize_params["code_challenge_method"] = "S256"
        if scopes:
            authorize_params["scope"] = " ".join(scopes)

        return _append_query_params(self._config.upstream.authorization_endpoint, authorize_params)

    async def handle_callback(
        self,
        *,
        state: "str",
        code: "str | None" = None,
        error: "str | None" = None,
        error_description: "str | None" = None,
    ) -> "str":
        """Consume single-use upstream callback state, exchange upstream code, and redirect downstream.

        Args:
            state: Single-use `transaction_id` returned by the upstream authorization server.
            code: Upstream authorization code when authorization succeeded.
            error: Optional upstream OAuth error code when authorization failed.
            error_description: Optional human-readable upstream error detail.

        Returns:
            Downstream client redirect URL containing either `code` (plus optional `state`
            and RFC 9207 `iss`) or forwarded `error` parameters (plus `iss`).

        Raises:
            OAuthProxyError: If `state` is unknown, expired, or replayed, or if upstream token
                exchange fails SSRF validation or returns an error/invalid payload.
        """
        pending = await self._consume_pending_authorization(state)
        issuer = self._config.base_url.rstrip("/")

        if error:
            error_params: dict[str, str] = {"error": error}
            if error_description:
                error_params["error_description"] = error_description
            if pending.client_state is not None:
                error_params["state"] = pending.client_state
            error_params["iss"] = issuer
            return _append_query_params(pending.redirect_uri, error_params)

        if not isinstance(code, str) or not code.strip():
            _raise_oauth_error("invalid_request", "Missing authorization code from upstream callback")

        proxy_callback_url = f"{issuer}{self._config.path_prefix}/callback"
        token_form: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code.strip(),
            "redirect_uri": proxy_callback_url,
            "code_verifier": pending.upstream_code_verifier,
        }
        if pending.resource is not None:
            token_form["resource"] = pending.resource
        token_payload = await self._post_upstream_token(token_form)

        proxy_code = secrets.token_urlsafe(32)
        auth_code_record = ProxyAuthCode(
            code=proxy_code,
            client_id=pending.client_id,
            redirect_uri=pending.redirect_uri,
            client_code_challenge=pending.client_code_challenge,
            upstream_token_response=token_payload,
            resource=pending.resource,
            expires_at=time.time() + self._config.state_ttl_seconds,
        )
        await self._store.set(
            self._code_key(proxy_code),
            encode_json(auth_code_record),
            expires_in=self._config.state_ttl_seconds,
        )

        redirect_params: dict[str, str] = {"code": proxy_code}
        if pending.client_state is not None:
            redirect_params["state"] = pending.client_state
        redirect_params["iss"] = issuer
        return _append_query_params(pending.redirect_uri, redirect_params)

    async def exchange_token(self, params: "Mapping[str, str]") -> "dict[str, Any]":
        """Exchange a single-use proxy authorization code or forward a refresh token request.

        Args:
            params: OAuth 2.1 token request form parameters (`grant_type`, `code`, `client_id`,
                `redirect_uri`, `code_verifier`, or `refresh_token`).

        Returns:
            Upstream OAuth token JSON dictionary.

        Raises:
            OAuthProxyError: If `grant_type` is unsupported, authorization code validation or
                PKCE `S256` verification fails, or upstream refresh fails.
        """
        if not isinstance(params, Mapping):
            _raise_oauth_error("invalid_request", "Token request parameters must be a mapping")

        grant_type = params.get("grant_type")
        if not isinstance(grant_type, str) or not grant_type:
            _raise_oauth_error("invalid_request", "Missing grant_type parameter")

        if grant_type == "authorization_code":
            return await self._exchange_authorization_code(params)

        if grant_type == "refresh_token":
            return await self._exchange_refresh_token(params)

        err = OAuthProxyError("unsupported_grant_type", f"Unsupported grant_type: {grant_type!r}")
        raise err

    async def _exchange_authorization_code(self, params: "Mapping[str, str]") -> "dict[str, Any]":
        code = params.get("code", "")
        client_id = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        code_verifier = params.get("code_verifier", "")

        if not isinstance(code, str) or not code or _contains_control_or_whitespace(code):
            _raise_oauth_error("invalid_grant", "Authorization code is missing or invalid")

        record = await self._consume_proxy_auth_code(code)
        if record.expires_at <= time.time():
            _raise_oauth_error("invalid_grant", "Authorization code has expired")

        if not isinstance(client_id, str) or not client_id or not hmac.compare_digest(client_id, record.client_id):
            _raise_oauth_error("invalid_grant", "client_id does not match authorization code")

        if (
            not isinstance(redirect_uri, str)
            or not redirect_uri
            or not hmac.compare_digest(redirect_uri, record.redirect_uri)
        ):
            _raise_oauth_error("invalid_grant", "redirect_uri does not match authorization code")

        if (
            not isinstance(code_verifier, str)
            or not code_verifier
            or not verify_pkce_s256(code_verifier, record.client_code_challenge)
        ):
            _raise_oauth_error("invalid_grant", "PKCE code_verifier verification failed")

        supplied_resource = params.get("resource")
        if supplied_resource is not None:
            if (
                not isinstance(supplied_resource, str)
                or _contains_control_chars(supplied_resource)
                or not supplied_resource.strip()
            ):
                _raise_oauth_error("invalid_target", "resource parameter is invalid")
            if record.resource is not None and not hmac.compare_digest(supplied_resource, record.resource):
                _raise_oauth_error("invalid_target", "resource does not match authorization request")

        response_payload = dict(record.upstream_token_response)
        upstream_refresh = response_payload.get("refresh_token")
        if isinstance(upstream_refresh, str) and upstream_refresh:
            proxy_refresh = f"mcp_rt_{secrets.token_urlsafe(32)}"
            await self._store_refresh_token(
                proxy_refresh,
                client_id=record.client_id,
                upstream_refresh_token=upstream_refresh,
                resource=record.resource,
            )
            response_payload["refresh_token"] = proxy_refresh
        return response_payload

    async def _exchange_refresh_token(self, params: "Mapping[str, str]") -> "dict[str, Any]":
        client_id = params.get("client_id")
        if not isinstance(client_id, str):
            _raise_oauth_error("invalid_client", "Missing client_id parameter")
        client = await self.resolve_client(client_id)
        if "refresh_token" not in client.grant_types:
            _raise_oauth_error("unauthorized_client", "Client is not authorized for refresh_token grant")

        refresh_token = params.get("refresh_token")
        if (
            not isinstance(refresh_token, str)
            or not refresh_token.strip()
            or _contains_control_or_whitespace(refresh_token)
        ):
            _raise_oauth_error("invalid_request", "Missing or invalid refresh_token parameter")
        cleaned_refresh_token = refresh_token.strip()

        refresh_key = self._refresh_key(cleaned_refresh_token)
        raw_binding = await self._store.get(refresh_key)
        if raw_binding is None:
            _raise_oauth_error("invalid_grant", "Refresh token is unknown or expired")
        try:
            binding = decode_json(raw_binding, target_type=_ProxyRefreshToken)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError) as exc:
            _raise_oauth_error("invalid_grant", "Refresh token record is invalid", cause=exc)

        if not hmac.compare_digest(binding.client_id, client.client_id):
            _raise_oauth_error("invalid_grant", "Refresh token is not bound to this client")

        supplied_resource = params.get("resource")
        if supplied_resource is not None:
            if (
                not isinstance(supplied_resource, str)
                or _contains_control_chars(supplied_resource)
                or not supplied_resource.strip()
            ):
                _raise_oauth_error("invalid_target", "resource parameter is invalid")
            if binding.resource is not None and not hmac.compare_digest(supplied_resource, binding.resource):
                _raise_oauth_error("invalid_target", "resource does not match original authorization")
        effective_resource = supplied_resource if supplied_resource is not None else binding.resource

        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": binding.upstream_refresh_token,
        }
        scope = params.get("scope")
        if isinstance(scope, str) and scope.strip():
            form_data["scope"] = scope.strip()
        if effective_resource is not None:
            form_data["resource"] = effective_resource

        upstream_response = await self._post_upstream_token(form_data)
        response_payload = dict(upstream_response)
        new_upstream_refresh = response_payload.get("refresh_token")
        if isinstance(new_upstream_refresh, str) and new_upstream_refresh:
            if not hmac.compare_digest(new_upstream_refresh, binding.upstream_refresh_token):
                await self._store.delete(refresh_key)
                new_proxy_refresh = f"mcp_rt_{secrets.token_urlsafe(32)}"
                await self._store_refresh_token(
                    new_proxy_refresh,
                    client_id=client.client_id,
                    upstream_refresh_token=new_upstream_refresh,
                    resource=effective_resource,
                )
                response_payload["refresh_token"] = new_proxy_refresh
            else:
                await self._store_refresh_token(
                    cleaned_refresh_token,
                    client_id=client.client_id,
                    upstream_refresh_token=new_upstream_refresh,
                    resource=effective_resource,
                )
                response_payload["refresh_token"] = cleaned_refresh_token
        return response_payload

    async def _store_refresh_token(
        self,
        proxy_refresh_token: "str",
        *,
        client_id: "str",
        upstream_refresh_token: "str",
        resource: "str | None",
    ) -> "None":
        record = _ProxyRefreshToken(
            client_id=client_id,
            upstream_refresh_token=upstream_refresh_token,
            resource=resource,
        )
        await self._store.set(
            self._refresh_key(proxy_refresh_token),
            encode_json(record),
            expires_in=self._config.client_ttl_seconds,
        )

    async def _consume_pending_authorization(self, state: "str") -> "PendingAuthorization":
        if not isinstance(state, str) or not state or _contains_control_or_whitespace(state):
            _raise_oauth_error("invalid_request", "Missing or invalid authorization state")

        txn_key = self._txn_key(state)
        async with self._lock:
            raw_pending = await self._store.get(txn_key)
            if raw_pending is not None:
                await self._store.delete(txn_key)

        if raw_pending is None:
            _raise_oauth_error("invalid_request", "Authorization state is unknown or already consumed")

        try:
            pending = decode_json(raw_pending, target_type=PendingAuthorization)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError) as exc:
            _raise_oauth_error("invalid_request", "Authorization state record is invalid", cause=exc)

        if pending.expires_at <= time.time():
            _raise_oauth_error("invalid_request", "Authorization state has expired")

        return pending

    async def _consume_proxy_auth_code(self, code: "str") -> "ProxyAuthCode":
        code_key = self._code_key(code)
        async with self._lock:
            raw_record = await self._store.get(code_key)
            if raw_record is not None:
                await self._store.delete(code_key)

        if raw_record is None:
            _raise_oauth_error("invalid_grant", "Authorization code is unknown or already consumed")

        try:
            return decode_json(raw_record, target_type=ProxyAuthCode)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError) as exc:
            _raise_oauth_error("invalid_grant", "Authorization code record is invalid", cause=exc)

    async def _load_client(self, client_id: "str") -> "RegisteredClient | None":
        raw_client = await self._store.get(self._client_key(client_id))
        if raw_client is None:
            return None
        try:
            return decode_json(raw_client, target_type=RegisteredClient)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
            return None

    async def _fetch_and_cache_cimd(self, client_id: "str") -> "RegisteredClient":
        try:
            validated_url = await resolve_and_validate_url(
                client_id,
                allow_insecure_http=self._config.allow_insecure_http,
                allow_private_networks=self._config.allow_private_networks,
            )
        except ValueError as exc:
            _raise_oauth_error("invalid_client", str(exc), cause=exc)

        parsed = urlsplit(validated_url)
        if not parsed.path or parsed.path == "/":
            _raise_oauth_error("invalid_client", "CIMD client_id URL must include a non-empty path")

        raw_body = await self._stream_cimd_document(validated_url)
        try:
            payload = decode_json(raw_body)
        except (SerializationException, ValueError, TypeError) as exc:
            _raise_oauth_error("invalid_client", "CIMD metadata response is not valid JSON", cause=exc)

        if not isinstance(payload, dict):
            _raise_oauth_error("invalid_client", "CIMD metadata document must be a JSON object")

        doc = cast("dict[str, Any]", payload)
        if doc.get("client_id") != client_id:
            _raise_oauth_error("invalid_client", "CIMD metadata client_id does not match requested client_id")

        validated_uris = self._validate_client_redirect_uris(doc.get("redirect_uris"))
        client_name = self._validate_optional_client_name(doc.get("client_name"))
        grant_types = self._validate_dcr_sequence(
            doc.get("grant_types"),
            field_name="grant_types",
            default=("authorization_code",),
            allowed=_SUPPORTED_GRANT_TYPES,
        )
        response_types = self._validate_dcr_sequence(
            doc.get("response_types"),
            field_name="response_types",
            default=("code",),
            allowed=_SUPPORTED_RESPONSE_TYPES,
        )
        auth_method = self._validate_dcr_auth_method(doc.get("token_endpoint_auth_method"))

        client = RegisteredClient(
            client_id=client_id,
            redirect_uris=validated_uris,
            client_name=client_name,
            grant_types=grant_types,
            response_types=response_types,
            token_endpoint_auth_method=auth_method,
            source="cimd",
            created_at=int(time.time()),
        )
        await self._store.set(
            self._client_key(client_id),
            encode_json(client),
            expires_in=self._config.client_ttl_seconds,
        )
        return client

    async def _stream_cimd_document(self, url: "str") -> "bytes":
        try:
            if self._http_client is not None:
                return await self._read_bounded_cimd_stream(self._http_client, url)
            async with httpx2.AsyncClient(
                follow_redirects=False,
                timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS,
            ) as raw_client:
                client: httpx2.AsyncClient = raw_client
                return await self._read_bounded_cimd_stream(client, url)
        except httpx2.HTTPError as exc:
            _raise_oauth_error("invalid_client", f"Failed to fetch CIMD metadata from {url}", cause=exc)

    async def _read_bounded_cimd_stream(self, client: "httpx2.AsyncClient", url: "str") -> "bytes":
        async with client.stream(
            "GET",
            url,
            headers={"Accept": "application/json"},
            follow_redirects=False,
            timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS,
        ) as response:
            if response.status_code != _HTTP_STATUS_OK:
                _raise_oauth_error(
                    "invalid_client",
                    f"CIMD metadata fetch failed with HTTP status {response.status_code}",
                )
            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except ValueError:
                    declared_size = -1
                if declared_size > self._config.max_cimd_bytes:
                    _raise_oauth_error(
                        "invalid_client",
                        f"CIMD metadata document exceeds max_cimd_bytes ({self._config.max_cimd_bytes})",
                    )

            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > self._config.max_cimd_bytes:
                    _raise_oauth_error(
                        "invalid_client",
                        f"CIMD metadata document exceeds max_cimd_bytes ({self._config.max_cimd_bytes})",
                    )
                chunks.append(chunk)
            return b"".join(chunks)

    async def _post_upstream_token(self, form_data: "dict[str, str]") -> "dict[str, Any]":
        token_endpoint = self._config.upstream.token_endpoint
        if not self._config.allow_private_networks:
            try:
                token_endpoint = await resolve_and_validate_url(
                    token_endpoint,
                    allow_insecure_http=self._config.allow_insecure_http,
                    allow_private_networks=False,
                )
            except ValueError as exc:
                _raise_oauth_error("server_error", str(exc), status_code=_HTTP_STATUS_BAD_GATEWAY, cause=exc)

        auth_method: TokenEndpointAuthMethod = self._config.upstream.token_endpoint_auth_method
        request_data = dict(form_data)
        basic_auth: tuple[str, str] | None = None
        if auth_method == "client_secret_basic":
            basic_auth = (self._config.upstream_client_id, self._config.upstream_client_secret)
        elif auth_method == "client_secret_post":
            request_data["client_id"] = self._config.upstream_client_id
            request_data["client_secret"] = self._config.upstream_client_secret
        else:
            request_data["client_id"] = self._config.upstream_client_id

        headers = {"Accept": "application/json"}
        try:
            if self._http_client is not None:
                response = await self._send_token_post(
                    self._http_client,
                    token_endpoint,
                    request_data,
                    headers,
                    basic_auth,
                )
            else:
                async with httpx2.AsyncClient(
                    follow_redirects=False,
                    timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS,
                ) as raw_client:
                    client: httpx2.AsyncClient = raw_client
                    response = await self._send_token_post(
                        client,
                        token_endpoint,
                        request_data,
                        headers,
                        basic_auth,
                    )
        except httpx2.HTTPError as exc:
            _raise_oauth_error(
                "server_error",
                "Upstream token endpoint request failed",
                status_code=_HTTP_STATUS_BAD_GATEWAY,
                cause=exc,
            )

        return self._parse_upstream_token_response(response)

    @staticmethod
    async def _send_token_post(
        client: "httpx2.AsyncClient",
        url: "str",
        data: "dict[str, str]",
        headers: "dict[str, str]",
        basic_auth: "tuple[str, str] | None",
    ) -> "httpx2.Response":
        if basic_auth is not None:
            return await client.post(
                url,
                data=data,
                headers=headers,
                auth=basic_auth,
                follow_redirects=False,
                timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS,
            )
        return await client.post(
            url,
            data=data,
            headers=headers,
            follow_redirects=False,
            timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS,
        )

    @staticmethod
    def _parse_upstream_token_response(response: "httpx2.Response") -> "dict[str, Any]":
        payload: dict[str, Any] | None = None
        try:
            decoded = decode_json(response.content)
        except (SerializationException, ValueError, TypeError):
            decoded = None
        if isinstance(decoded, dict):
            payload = cast("dict[str, Any]", decoded)

        if response.status_code != _HTTP_STATUS_OK:
            if payload is not None and isinstance(payload.get("error"), str) and payload["error"]:
                err_code = payload["error"]
                err_desc = payload.get("error_description")
                description = (
                    err_desc if isinstance(err_desc, str) and err_desc else f"Upstream returned error {err_code!r}"
                )
                _raise_oauth_error(err_code, description)
            err_code = "server_error" if response.status_code >= _HTTP_STATUS_SERVER_ERROR_MIN else "invalid_grant"
            _raise_oauth_error(
                err_code,
                f"Upstream token endpoint returned HTTP {response.status_code}",
            )

        if payload is None:
            _raise_oauth_error("server_error", "Upstream token response is not a valid JSON object")

        raw_error = payload.get("error")
        if raw_error is not None and raw_error != "" and raw_error is not False:
            err_code = raw_error if isinstance(raw_error, str) else "invalid_grant"
            raw_desc = payload.get("error_description")
            description = (
                raw_desc if isinstance(raw_desc, str) and raw_desc else f"Upstream returned error {err_code!r}"
            )
            _raise_oauth_error(err_code, description)

        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            _raise_oauth_error("server_error", "Upstream token response missing access_token")

        return payload

    def _validate_client_redirect_uris(self, raw_uris: "object") -> "tuple[str, ...]":
        if isinstance(raw_uris, (str, bytes)) or not isinstance(raw_uris, Sequence) or not raw_uris:
            _raise_oauth_error("invalid_redirect_uri", "redirect_uris must be a non-empty list of valid URIs")
        validated: list[str] = []
        for raw_uri in cast("Sequence[object]", raw_uris):
            if not isinstance(raw_uri, str):
                _raise_oauth_error("invalid_redirect_uri", "redirect_uris entries must be strings")
            try:
                uri = validate_redirect_uri(
                    raw_uri,
                    allowed_redirect_uris=self._config.allowed_redirect_uris,
                    allowed_redirect_hosts=self._config.allowed_redirect_hosts,
                    allow_loopback_http=self._config.allow_loopback_redirects,
                )
            except (ValueError, TypeError) as exc:
                _raise_oauth_error("invalid_redirect_uri", str(exc), cause=exc)
            validated.append(uri)
        return tuple(dict.fromkeys(validated))

    @staticmethod
    def _validate_optional_client_name(raw_name: "object") -> "str | None":
        if raw_name is None:
            return None
        if not isinstance(raw_name, str) or _contains_control_chars(raw_name) or not raw_name.strip():
            _raise_oauth_error(
                "invalid_client_metadata",
                "client_name must be a non-empty string without control characters",
            )
        return raw_name.strip()

    @staticmethod
    def _validate_dcr_sequence(
        raw_value: "object",
        *,
        field_name: "str",
        default: "tuple[str, ...]",
        allowed: "frozenset[str]",
    ) -> "tuple[str, ...]":
        if raw_value is None:
            return default
        if isinstance(raw_value, (str, bytes)) or not isinstance(raw_value, Sequence) or not raw_value:
            _raise_oauth_error("invalid_client_metadata", f"{field_name} must be a non-empty list of strings")
        items: list[str] = []
        for entry in cast("Sequence[object]", raw_value):
            if not isinstance(entry, str) or entry not in allowed:
                _raise_oauth_error("invalid_client_metadata", f"Unsupported {field_name} entry: {entry!r}")
            items.append(entry)
        return tuple(dict.fromkeys(items))

    @staticmethod
    def _validate_dcr_auth_method(raw_method: "object") -> "str":
        if raw_method is None:
            return _DEFAULT_DCR_AUTH_METHOD
        if not isinstance(raw_method, str) or raw_method not in _SUPPORTED_DCR_AUTH_METHODS:
            _raise_oauth_error(
                "invalid_client_metadata",
                f"Unsupported token_endpoint_auth_method: {raw_method!r}",
            )
        return raw_method

    @staticmethod
    def _client_key(client_id: "str") -> "str":
        digest = hashlib.sha256(client_id.encode("utf-8")).hexdigest()
        return f"mcp-oauth:client:{digest}"

    @staticmethod
    def _txn_key(transaction_id: "str") -> "str":
        return f"mcp-oauth:txn:{transaction_id}"

    @staticmethod
    def _code_key(code: "str") -> "str":
        return f"mcp-oauth:code:{code}"

    @staticmethod
    def _refresh_key(refresh_token: "str") -> "str":
        digest = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
        return f"mcp-oauth:refresh:{digest}"

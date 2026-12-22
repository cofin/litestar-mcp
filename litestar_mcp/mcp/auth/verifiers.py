"""OAuth 2.1 bearer token verifiers (static, RFC 7662 introspection, and lazy JWKS/JWT)."""

import asyncio
import hashlib
import hmac
import importlib
import math
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx2
from litestar.exceptions import SerializationException

from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.auth.models import VerifiedToken
from litestar_mcp.mcp.auth.security import resolve_and_validate_url, validate_outbound_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = (
    "GOOGLE_TOKENINFO_URL",
    "IntrospectionTokenVerifier",
    "JWTVerifier",
    "StaticTokenVerifier",
    "TokenInfoVerifier",
    "TokenVerifier",
)

GOOGLE_TOKENINFO_URL: str = "https://oauth2.googleapis.com/tokeninfo"
"""Google endpoint that describes opaque Google access tokens."""

_HTTP_STATUS_OK = 200
_DEFAULT_JWT_ALGORITHMS = ("RS256", "ES256", "PS256", "EdDSA")
_KNOWN_STATIC_TOKEN_KEYS = frozenset(
    {
        "aud",
        "audience",
        "claims",
        "client_id",
        "exp",
        "expires_at",
        "iss",
        "issuer",
        "scope",
        "scopes",
        "scp",
        "sub",
        "subject",
    }
)


def _import_pyjwt() -> "Any":
    try:
        return importlib.import_module("jwt")
    except ImportError as exc:
        raise MissingDependencyError(
            package="pyjwt",
            install_package="pyjwt[crypto]",
            extra="oauth",
        ) from exc


def _extract_scopes(claims: "Mapping[str, Any]") -> "tuple[str, ...]":
    scopes: list[str] = []
    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        scopes.extend(item for item in raw_scope.split() if item)
    raw_scp = claims.get("scp")
    if isinstance(raw_scp, str):
        scopes.extend(item for item in raw_scp.split() if item)
    elif isinstance(raw_scp, Sequence) and not isinstance(raw_scp, bytes):
        for item in raw_scp:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    scopes.extend(cleaned.split())
    return tuple(dict.fromkeys(scopes))


def _validate_positive_seconds(value: "float", *, field_name: "str") -> "float":
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{field_name} must be a positive finite number of seconds"
        raise ValueError(msg)
    return float(value)


def _normalize_audience_config(value: "object", *, field_name: "str") -> "tuple[str, ...]":
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            msg = f"{field_name} must not be empty"
            raise ValueError(msg)
        return (cleaned,)
    if isinstance(value, bytes) or not isinstance(value, Sequence):
        msg = f"{field_name} must be a non-empty string or sequence of non-empty strings"
        raise TypeError(msg)
    items: list[str] = []
    for raw_item in value:
        if not isinstance(raw_item, str) or not raw_item.strip():
            msg = f"{field_name} entries must be non-empty strings"
            raise ValueError(msg)
        items.append(raw_item.strip())
    if not items:
        msg = f"{field_name} must contain at least one audience value"
        raise ValueError(msg)
    return tuple(dict.fromkeys(items))


def _parse_audience_claim(raw_aud: "object") -> "tuple[str, ...] | None":
    if raw_aud is None:
        return ()
    if isinstance(raw_aud, str):
        return (raw_aud,) if raw_aud else None
    if isinstance(raw_aud, list):
        if not all(isinstance(item, str) and bool(item) for item in raw_aud):
            return None
        return tuple(dict.fromkeys(raw_aud))
    return None


def _parse_expires_at(raw_exp: "object") -> "tuple[bool, int | None]":
    if raw_exp is None:
        return True, None
    if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)) or not math.isfinite(raw_exp):
        return False, None
    if raw_exp <= time.time():
        return False, None
    return True, int(raw_exp)


def _normalize_static_record(record: "object") -> "VerifiedToken":
    if isinstance(record, VerifiedToken):
        return record
    if not isinstance(record, Mapping):
        msg = "Static token entry must be a VerifiedToken or mapping"
        raise TypeError(msg)

    raw_subject = record.get("subject", record.get("sub"))
    if not isinstance(raw_subject, str) or not raw_subject.strip():
        msg = "Static token mapping must define a non-empty 'subject' or 'sub' string"
        raise ValueError(msg)

    raw_client_id = record.get("client_id")
    if raw_client_id is not None and not isinstance(raw_client_id, str):
        msg = "Static token 'client_id' must be a string when provided"
        raise ValueError(msg)

    scopes = _normalize_static_scopes(record)

    raw_issuer = record.get("issuer", record.get("iss"))
    if raw_issuer is not None and not isinstance(raw_issuer, str):
        msg = "Static token 'issuer' must be a string when provided"
        raise ValueError(msg)

    audience = _normalize_static_audience(record.get("audience", record.get("aud")))
    expires_at = _normalize_static_expiration(record.get("expires_at", record.get("exp")))

    raw_claims = record.get("claims")
    if raw_claims is not None:
        if not isinstance(raw_claims, Mapping):
            msg = "Static token 'claims' must be a mapping when provided"
            raise TypeError(msg)
        claims = dict(raw_claims)
    else:
        claims = {key: value for key, value in record.items() if key not in _KNOWN_STATIC_TOKEN_KEYS}

    return VerifiedToken(
        subject=raw_subject,
        client_id=raw_client_id,
        scopes=scopes,
        issuer=raw_issuer,
        audience=audience,
        expires_at=expires_at,
        claims=claims,
    )


def _normalize_static_scopes(record: "Mapping[str, Any]") -> "tuple[str, ...]":
    if "scopes" not in record or record["scopes"] is None:
        return _extract_scopes(record)
    raw_scopes = record["scopes"]
    if isinstance(raw_scopes, str):
        return tuple(dict.fromkeys(item for item in raw_scopes.split() if item))
    if isinstance(raw_scopes, Sequence) and not isinstance(raw_scopes, bytes):
        items: list[str] = []
        for item in raw_scopes:
            if not isinstance(item, str) or not item.strip():
                msg = "Static token 'scopes' entries must be non-empty strings"
                raise ValueError(msg)
            items.append(item.strip())
        return tuple(dict.fromkeys(items))
    msg = "Static token 'scopes' must be a sequence of strings or space-delimited string"
    raise TypeError(msg)


def _normalize_static_audience(raw_audience: "object") -> "tuple[str, ...]":
    if raw_audience is None:
        return ()
    if isinstance(raw_audience, str):
        return (raw_audience,) if raw_audience else ()
    if isinstance(raw_audience, Sequence) and not isinstance(raw_audience, bytes):
        items: list[str] = []
        for item in raw_audience:
            if not isinstance(item, str) or not item:
                msg = "Static token 'audience' entries must be non-empty strings"
                raise ValueError(msg)
            items.append(item)
        return tuple(dict.fromkeys(items))
    msg = "Static token 'audience' must be a string or sequence of strings"
    raise TypeError(msg)


def _normalize_static_expiration(raw_exp: "object") -> "int | None":
    if raw_exp is None:
        return None
    if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)) or not math.isfinite(raw_exp):
        msg = "Static token 'expires_at' must be a finite numeric timestamp"
        raise ValueError(msg)
    return int(raw_exp)


@runtime_checkable
class TokenVerifier(Protocol):
    """Protocol implemented by OAuth 2.1 bearer token verifiers."""

    async def verify_token(self, token: "str") -> "VerifiedToken | None":
        """Validate a bearer token and return a `VerifiedToken`, or `None` if rejected."""
        ...


class StaticTokenVerifier:
    """In-memory bearer token verifier for development, CI, and static service credentials."""

    __slots__ = ("_entries",)

    def __init__(
        self,
        tokens: "Mapping[str, VerifiedToken | Mapping[str, Any]]",
    ) -> "None":
        raw_tokens: object = tokens
        if not isinstance(raw_tokens, Mapping):
            msg = "tokens must be a mapping from bearer token strings to token records"
            raise TypeError(msg)
        entries: list[tuple[bytes, VerifiedToken]] = []
        for raw_token, raw_record in raw_tokens.items():
            if not isinstance(raw_token, str) or not raw_token.strip():
                msg = "Static token keys must be non-empty strings"
                raise ValueError(msg)
            digest = hashlib.sha256(raw_token.encode("utf-8")).digest()
            entries.append((digest, _normalize_static_record(raw_record)))
        self._entries: tuple[tuple[bytes, VerifiedToken], ...] = tuple(entries)

    async def verify_token(self, token: "str") -> "VerifiedToken | None":
        """Validate a bearer token in constant time across all configured digests.

        Args:
            token: Raw bearer token string extracted from the `Authorization` header.

        Returns:
            Matching `VerifiedToken` when valid and unexpired; otherwise `None`.
        """
        if not isinstance(token, str) or not token.strip():
            return None
        candidate_digest = hashlib.sha256(token.encode("utf-8")).digest()
        matched: VerifiedToken | None = None
        for digest, record in self._entries:
            if hmac.compare_digest(candidate_digest, digest):
                matched = record
        if matched is None:
            return None
        if matched.expires_at is not None and matched.expires_at <= time.time():
            return None
        return matched


class IntrospectionTokenVerifier:
    """RFC 7662 opaque OAuth 2.0 token introspection verifier over `httpx2`."""

    __slots__ = (
        "_allow_insecure_http",
        "_allow_private_networks",
        "_client_id",
        "_client_secret",
        "_expected_audience",
        "_expected_issuer",
        "_headers",
        "_http_client",
        "_introspection_url",
        "_timeout",
    )

    def __init__(
        self,
        *,
        introspection_url: "str",
        client_id: "str | None" = None,
        client_secret: "str | None" = None,
        expected_issuer: "str | None" = None,
        expected_audience: "str | Sequence[str] | None" = None,
        timeout: "float" = 10.0,
        headers: "Mapping[str, str] | None" = None,
        allow_insecure_http: "bool" = False,
        allow_private_networks: "bool" = False,
        http_client: "httpx2.AsyncClient | None" = None,
    ) -> "None":
        self._introspection_url = validate_outbound_url(
            introspection_url,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=allow_private_networks,
        )
        raw_client_id: object = client_id
        raw_client_secret: object = client_secret
        raw_expected_issuer: object = expected_issuer
        if raw_client_id is not None and (not isinstance(raw_client_id, str) or not raw_client_id.strip()):
            msg = "client_id must be a non-empty string when provided"
            raise ValueError(msg)
        if raw_client_secret is not None and not isinstance(raw_client_secret, str):
            msg = "client_secret must be a string when provided"
            raise ValueError(msg)
        if raw_client_secret is not None and raw_client_id is None:
            msg = "client_id must be provided when client_secret is set"
            raise ValueError(msg)
        if raw_expected_issuer is not None and (
            not isinstance(raw_expected_issuer, str) or not raw_expected_issuer.strip()
        ):
            msg = "expected_issuer must be a non-empty string when provided"
            raise ValueError(msg)

        self._client_id: str | None = raw_client_id if isinstance(raw_client_id, str) else None
        self._client_secret: str | None = raw_client_secret if isinstance(raw_client_secret, str) else None
        self._expected_issuer: str | None = (
            raw_expected_issuer.strip() if isinstance(raw_expected_issuer, str) else None
        )
        self._expected_audience = (
            _normalize_audience_config(expected_audience, field_name="expected_audience")
            if expected_audience is not None
            else None
        )
        self._timeout = _validate_positive_seconds(timeout, field_name="timeout")
        self._headers = dict(headers) if headers is not None else {}
        self._allow_insecure_http = allow_insecure_http
        self._allow_private_networks = allow_private_networks
        self._http_client = http_client

    async def _post_introspection(
        self,
        client: "httpx2.AsyncClient",
        url: "str",
        token: "str",
    ) -> "httpx2.Response":
        request_headers = {"Accept": "application/json", **self._headers}
        if self._client_id is not None and self._client_secret is not None:
            return await client.post(
                url,
                data={"token": token},
                headers=request_headers,
                auth=(self._client_id, self._client_secret),
                follow_redirects=False,
                timeout=self._timeout,
            )
        return await client.post(
            url,
            data={"token": token},
            headers=request_headers,
            follow_redirects=False,
            timeout=self._timeout,
        )

    async def verify_token(self, token: "str") -> "VerifiedToken | None":
        """Introspect an opaque bearer token against the configured RFC 7662 endpoint.

        Args:
            token: Raw bearer token string extracted from the `Authorization` header.

        Returns:
            A `VerifiedToken` when the endpoint reports `active: true` and all
            expiration, issuer, audience, and subject checks succeed; otherwise `None`.
        """
        if not isinstance(token, str) or not token.strip():
            return None

        payload = await _fetch_token_payload(
            self._introspection_url,
            lambda client, url: self._post_introspection(client, url, token),
            http_client=self._http_client,
            timeout=self._timeout,
            allow_insecure_http=self._allow_insecure_http,
            allow_private_networks=self._allow_private_networks,
        )
        if payload is None:
            return None

        return self._parse_introspection_payload(payload)

    def _parse_introspection_payload(self, payload: "dict[str, Any]") -> "VerifiedToken | None":
        if payload.get("active") is not True:
            return None

        exp_valid, expires_at = _parse_expires_at(payload.get("exp"))
        issuer = _validate_expected_issuer(payload.get("iss"), self._expected_issuer)
        audience = _parse_audience_claim(payload.get("aud"))
        subject = _extract_introspection_subject(payload)
        if (
            not exp_valid
            or (payload.get("iss") is not None and issuer is None)
            or (self._expected_issuer is not None and issuer != self._expected_issuer)
        ):
            return None
        if audience is None or (
            self._expected_audience is not None and not any(aud in self._expected_audience for aud in audience)
        ):
            return None
        if subject is None:
            return None

        return VerifiedToken(
            subject=subject,
            client_id=_extract_client_id(payload),
            scopes=_extract_scopes(payload),
            issuer=issuer,
            audience=audience,
            expires_at=expires_at,
            claims=payload,
        )


class TokenInfoVerifier:
    """Verifier for opaque access tokens that a provider describes without RFC 7662 introspection.

    The defaults check Google access tokens against Google's `tokeninfo`
    endpoint, so pass your OAuth client ID as `audience`. For another OpenID
    Connect provider, set `url` to its `userinfo` endpoint and turn on
    `use_bearer_header`.

    Most `userinfo` responses do not say which client a token was issued to.
    Set `audience` to `None` only if you accept tokens that the provider issued
    to any of its clients.
    """

    __slots__ = (
        "_allow_insecure_http",
        "_allow_private_networks",
        "_audience",
        "_cache",
        "_cache_max_entries",
        "_cache_ttl_seconds",
        "_http_client",
        "_issuer",
        "_require_verified_email",
        "_timeout",
        "_url",
        "_use_bearer_header",
    )

    def __init__(
        self,
        *,
        audience: "str | Sequence[str] | None",
        url: "str" = GOOGLE_TOKENINFO_URL,
        use_bearer_header: "bool" = False,
        issuer: "str | None" = None,
        require_verified_email: "bool" = False,
        cache_ttl_seconds: "float | None" = None,
        cache_max_entries: "int" = 1024,
        timeout: "float" = 10.0,
        allow_insecure_http: "bool" = False,
        allow_private_networks: "bool" = False,
        http_client: "httpx2.AsyncClient | None" = None,
    ) -> "None":
        """Initialize the verifier.

        Args:
            audience: OAuth client IDs that a token may be issued to, or `None` to skip the check.
                Both `aud` and `azp` must match when the response includes them.
            url: Endpoint that describes a token.
            use_bearer_header: Send the token in the `Authorization` header instead of the
                `access_token` form field. It never goes in the URL, where it could be logged.
            issuer: Issuer recorded on verified tokens. A response with a different `iss` is rejected.
            require_verified_email: Reject tokens unless the response has a verified email address.
            cache_ttl_seconds: How long to reuse a successful result. A revoked token stays valid
                for up to this long. `None` turns caching off.
            cache_max_entries: Maximum number of cached results.
            timeout: Request timeout in seconds.
            allow_insecure_http: Permit an `http://` endpoint.
            allow_private_networks: Permit private, loopback, and link-local endpoint addresses.
            http_client: Optional caller-managed HTTP client.

        Raises:
            ValueError: If an argument is empty or out of range.
        """
        self._url = validate_outbound_url(
            url,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=allow_private_networks,
        )
        if issuer is not None and not issuer.strip():
            msg = "issuer must be a non-empty string when provided"
            raise ValueError(msg)
        if isinstance(cache_max_entries, bool) or cache_max_entries <= 0:
            msg = "cache_max_entries must be a positive integer"
            raise ValueError(msg)
        self._audience = _normalize_audience_config(audience, field_name="audience") if audience is not None else None
        self._use_bearer_header = use_bearer_header
        self._issuer = issuer.strip() if issuer is not None else None
        self._require_verified_email = require_verified_email
        self._cache_ttl_seconds = (
            _validate_positive_seconds(cache_ttl_seconds, field_name="cache_ttl_seconds")
            if cache_ttl_seconds is not None
            else None
        )
        self._cache_max_entries = cache_max_entries
        self._cache: OrderedDict[bytes, tuple[float, VerifiedToken]] = OrderedDict()
        self._timeout = _validate_positive_seconds(timeout, field_name="timeout")
        self._allow_insecure_http = allow_insecure_http
        self._allow_private_networks = allow_private_networks
        self._http_client = http_client

    async def verify_token(self, token: "str") -> "VerifiedToken | None":
        """Look up an opaque bearer token at the configured endpoint.

        Args:
            token: Raw bearer token string extracted from the `Authorization` header.

        Returns:
            A `VerifiedToken` when the endpoint accepts the token and the audience, expiration,
            issuer, subject, and email checks pass. Otherwise `None`.
        """
        if not isinstance(token, str) or not token.strip() or not token.isascii() or not token.isprintable():
            return None
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        cached = self._read_cache(digest)
        if cached is not None:
            return cached
        payload = await _fetch_token_payload(
            self._url,
            lambda client, url: self._send_token(client, url, token),
            http_client=self._http_client,
            timeout=self._timeout,
            allow_insecure_http=self._allow_insecure_http,
            allow_private_networks=self._allow_private_networks,
        )
        verified = self._parse_payload(payload) if payload is not None else None
        if verified is not None:
            self._write_cache(digest, verified)
        return verified

    async def _send_token(self, client: "httpx2.AsyncClient", url: "str", token: "str") -> "httpx2.Response":
        headers = {"Accept": "application/json"}
        if self._use_bearer_header:
            headers["Authorization"] = f"Bearer {token}"
            return await client.get(url, headers=headers, follow_redirects=False, timeout=self._timeout)
        return await client.post(
            url, data={"access_token": token}, headers=headers, follow_redirects=False, timeout=self._timeout
        )

    def _parse_payload(self, payload: "dict[str, Any]") -> "VerifiedToken | None":
        claims = dict(payload)
        for name in ("exp", "expires_in"):
            if isinstance(claims.get(name), str) and claims[name].isdecimal():
                claims[name] = int(claims[name])
        if isinstance(claims.get("email_verified"), str):
            claims["email_verified"] = claims["email_verified"].lower() == "true"
        lifetime = claims.get("expires_in")
        if claims.get("exp") is None and lifetime is not None:
            is_number = isinstance(lifetime, (int, float)) and not isinstance(lifetime, bool)
            claims["exp"] = time.time() + lifetime if is_number else lifetime

        subject = claims.get("sub")
        issuer = claims.get("iss", self._issuer)
        exp_valid, expires_at = _parse_expires_at(claims.get("exp"))
        party = claims.get("azp")
        audience = _parse_audience_claim(claims.get("aud") if claims.get("aud") is not None else party)
        email_valid = claims.get("email_verified") is True and bool(claims.get("email"))
        if (
            not exp_valid
            or not isinstance(subject, str)
            or not subject.strip()
            or audience is None
            or (self._audience is not None and not any(item in self._audience for item in audience))
            or (self._audience is not None and party is not None and party not in self._audience)
            or (self._issuer is not None and issuer != self._issuer)
            or (self._require_verified_email and not email_valid)
        ):
            return None
        return VerifiedToken(
            subject=subject,
            client_id=_extract_client_id(claims),
            scopes=_extract_scopes(claims),
            issuer=issuer if isinstance(issuer, str) else None,
            audience=audience,
            expires_at=expires_at,
            claims=claims,
        )

    def _read_cache(self, digest: "bytes") -> "VerifiedToken | None":
        entry = self._cache.get(digest)
        if entry is None:
            return None
        expires_at, verified = entry
        if expires_at <= time.time():
            del self._cache[digest]
            return None
        self._cache.move_to_end(digest)
        return verified

    def _write_cache(self, digest: "bytes", verified: "VerifiedToken") -> "None":
        if self._cache_ttl_seconds is None:
            return
        expires_at = time.time() + self._cache_ttl_seconds
        if verified.expires_at is not None:
            expires_at = min(expires_at, verified.expires_at)
        self._cache[digest] = (expires_at, verified)
        self._cache.move_to_end(digest)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)


async def _fetch_token_payload(
    url: "str",
    send: "Callable[[httpx2.AsyncClient, str], Awaitable[httpx2.Response]]",
    *,
    http_client: "httpx2.AsyncClient | None",
    timeout: "float",
    allow_insecure_http: "bool",
    allow_private_networks: "bool",
) -> "dict[str, Any] | None":
    """Ask a provider endpoint about a token, returning its JSON object or `None` for any failure."""
    if not allow_private_networks:
        url = await resolve_and_validate_url(
            url,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=False,
        )
    try:
        if http_client is not None:
            response = await send(http_client, url)
        else:
            async with httpx2.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                response = await send(client, url)
    except httpx2.HTTPError:
        return None
    if response.status_code != _HTTP_STATUS_OK:
        return None
    try:
        payload = decode_json(response.content)
    except (SerializationException, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _validate_expected_issuer(raw_iss: "object", expected_issuer: "str | None") -> "str | None":
    if raw_iss is None:
        return None
    if not isinstance(raw_iss, str) or not raw_iss:
        return None
    if expected_issuer is not None and raw_iss != expected_issuer:
        return None
    return raw_iss


def _extract_introspection_subject(payload: "Mapping[str, Any]") -> "str | None":
    for key in ("sub", "username", "client_id"):
        candidate = payload.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return None


def _extract_client_id(payload: "Mapping[str, Any]") -> "str | None":
    for key in ("client_id", "azp"):
        candidate = payload.get(key)
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _normalize_algorithms(algorithms: "object") -> "tuple[str, ...]":
    if isinstance(algorithms, (str, bytes)) or not isinstance(algorithms, Sequence):
        msg = "algorithms must be a sequence of JWT signing algorithm names"
        raise TypeError(msg)
    normalized: list[str] = []
    for raw_alg in algorithms:
        if not isinstance(raw_alg, str) or not raw_alg.strip():
            msg = "algorithms entries must be non-empty strings"
            raise ValueError(msg)
        cleaned = raw_alg.strip()
        if cleaned.lower() == "none":
            msg = 'Algorithm "none" is prohibited for JWT verification'
            raise ValueError(msg)
        normalized.append(cleaned)
    if not normalized:
        msg = "algorithms must contain at least one signing algorithm"
        raise ValueError(msg)
    return tuple(dict.fromkeys(normalized))


class JWTVerifier:
    """Async JWT bearer token verifier supporting JWKS caching and RFC 9207 issuer checks."""

    __slots__ = (
        "_algorithms",
        "_allow_insecure_http",
        "_allow_private_networks",
        "_audience",
        "_http_client",
        "_issuer",
        "_jwks_cache_ttl_seconds",
        "_jwks_fetched_at",
        "_jwks_keys_by_kid",
        "_jwks_last_attempt_at",
        "_jwks_lock",
        "_jwks_min_refresh_interval_seconds",
        "_jwks_signing_keys",
        "_jwks_uri",
        "_jwt",
        "_leeway_seconds",
        "_static_public_key",
        "_timeout",
    )

    def __init__(
        self,
        *,
        issuer: "str",
        audience: "str | Sequence[str]",
        jwks_uri: "str | None" = None,
        public_key: "str | bytes | Mapping[str, Any] | None" = None,
        algorithms: "Sequence[str]" = _DEFAULT_JWT_ALGORITHMS,
        jwks_cache_ttl_seconds: "float" = 300.0,
        jwks_min_refresh_interval_seconds: "float" = 5.0,
        leeway_seconds: "float" = 30.0,
        timeout: "float" = 10.0,
        allow_insecure_http: "bool" = False,
        allow_private_networks: "bool" = False,
        http_client: "httpx2.AsyncClient | None" = None,
    ) -> "None":
        jwt_mod = _import_pyjwt()
        if not isinstance(issuer, str) or not issuer.strip():
            msg = "issuer must be a non-empty string"
            raise ValueError(msg)
        if (jwks_uri is None) == (public_key is None):
            msg = "Exactly one of jwks_uri or public_key must be provided"
            raise ValueError(msg)

        normalized_audience = _normalize_audience_config(audience, field_name="audience")
        self._issuer = issuer.strip()
        self._audience: str | list[str] = (
            normalized_audience[0] if isinstance(audience, str) else list(normalized_audience)
        )
        self._algorithms = _normalize_algorithms(algorithms)
        self._jwks_cache_ttl_seconds = _validate_positive_seconds(
            jwks_cache_ttl_seconds,
            field_name="jwks_cache_ttl_seconds",
        )
        self._jwks_min_refresh_interval_seconds = _validate_positive_seconds(
            jwks_min_refresh_interval_seconds,
            field_name="jwks_min_refresh_interval_seconds",
        )
        self._leeway_seconds = _validate_positive_seconds(leeway_seconds, field_name="leeway_seconds")
        self._timeout = _validate_positive_seconds(timeout, field_name="timeout")
        self._allow_insecure_http = allow_insecure_http
        self._allow_private_networks = allow_private_networks
        self._http_client = http_client
        self._jwt: Any = jwt_mod

        self._jwks_uri: str | None = None
        self._static_public_key: Any = None
        if jwks_uri is not None:
            self._jwks_uri = validate_outbound_url(
                jwks_uri,
                allow_insecure_http=allow_insecure_http,
                allow_private_networks=allow_private_networks,
            )
        else:
            self._static_public_key = self._prepare_static_public_key(jwt_mod, public_key)

        self._jwks_lock = asyncio.Lock()
        self._jwks_fetched_at: float | None = None
        self._jwks_last_attempt_at: float | None = None
        self._jwks_keys_by_kid: dict[str, Any] = {}
        self._jwks_signing_keys: tuple[Any, ...] = ()

    @staticmethod
    def _prepare_static_public_key(jwt_mod: "Any", public_key: "object") -> "Any":
        if isinstance(public_key, Mapping):
            try:
                return jwt_mod.PyJWK.from_dict(dict(public_key)).key
            except (jwt_mod.PyJWTError, KeyError, TypeError, ValueError) as exc:
                msg = "public_key mapping is not a valid JWK"
                raise ValueError(msg) from exc
        if isinstance(public_key, str):
            if not public_key.strip():
                msg = "public_key string must not be empty"
                raise ValueError(msg)
            return public_key
        if isinstance(public_key, bytes):
            if not public_key.strip():
                msg = "public_key bytes must not be empty"
                raise ValueError(msg)
            return public_key
        msg = "public_key must be a PEM string, bytes, or JWK mapping"
        raise TypeError(msg)

    def _select_cached_key(self, kid: "str | None") -> "Any | None":
        if kid is not None:
            return self._jwks_keys_by_kid.get(kid)
        if len(self._jwks_signing_keys) == 1:
            return self._jwks_signing_keys[0]
        return None

    async def _fetch_jwks_response(self, url: "str") -> "httpx2.Response | None":
        try:
            if self._http_client is not None:
                return await self._http_client.get(
                    url,
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                    timeout=self._timeout,
                )
            async with httpx2.AsyncClient(timeout=self._timeout, follow_redirects=False) as raw_client:
                client: httpx2.AsyncClient = raw_client
                return await client.get(
                    url,
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                    timeout=self._timeout,
                )
        except httpx2.HTTPError:
            return None

    async def _refresh_jwks_locked(self) -> "bool":
        jwks_uri = self._jwks_uri
        if jwks_uri is None:
            return False
        self._jwks_last_attempt_at = time.monotonic()
        target_url = jwks_uri
        if not self._allow_private_networks:
            target_url = await resolve_and_validate_url(
                jwks_uri,
                allow_insecure_http=self._allow_insecure_http,
                allow_private_networks=False,
            )

        response = await self._fetch_jwks_response(target_url)
        if response is None or response.status_code != _HTTP_STATUS_OK:
            return False

        try:
            payload = decode_json(response.content)
        except (SerializationException, ValueError, TypeError):
            return False
        if not isinstance(payload, dict):
            return False
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list):
            return False

        keys_by_kid: dict[str, Any] = {}
        signing_keys: list[Any] = []
        for raw_jwk in raw_keys:
            if not isinstance(raw_jwk, Mapping) or raw_jwk.get("use") == "enc":
                continue
            try:
                signing_key = self._jwt.PyJWK.from_dict(dict(raw_jwk)).key
            except (self._jwt.PyJWTError, KeyError, TypeError, ValueError):
                continue
            signing_keys.append(signing_key)
            jwk_kid = raw_jwk.get("kid")
            if isinstance(jwk_kid, str) and jwk_kid:
                keys_by_kid[jwk_kid] = signing_key

        self._jwks_keys_by_kid = keys_by_kid
        self._jwks_signing_keys = tuple(signing_keys)
        self._jwks_fetched_at = time.monotonic()
        return True

    async def _resolve_jwks_key(self, kid: "str | None") -> "Any | None":
        async with self._jwks_lock:
            now = time.monotonic()
            can_attempt_refresh = (
                self._jwks_last_attempt_at is None
                or (now - self._jwks_last_attempt_at) >= self._jwks_min_refresh_interval_seconds
            )
            cache_stale = self._jwks_fetched_at is None or (now - self._jwks_fetched_at) >= self._jwks_cache_ttl_seconds
            if cache_stale:
                if not can_attempt_refresh:
                    return None
                refreshed = await self._refresh_jwks_locked()
                if not refreshed:
                    return None
                now = time.monotonic()
                can_attempt_refresh = (
                    self._jwks_last_attempt_at is None
                    or (now - self._jwks_last_attempt_at) >= self._jwks_min_refresh_interval_seconds
                )

            key = self._select_cached_key(kid)
            if key is not None:
                return key

            if kid is not None and self._jwks_fetched_at is not None and can_attempt_refresh:
                await self._refresh_jwks_locked()
                return self._select_cached_key(kid)

            return None

    def _read_unverified_kid(self, token: "str") -> "tuple[bool, str | None]":
        try:
            header = self._jwt.get_unverified_header(token)
        except self._jwt.PyJWTError:
            return False, None
        if not isinstance(header, Mapping):
            return False, None
        raw_alg = header.get("alg")
        if isinstance(raw_alg, str) and raw_alg.lower() == "none":
            return False, None
        raw_kid = header.get("kid")
        if raw_kid is not None and (not isinstance(raw_kid, str) or not raw_kid):
            return False, None
        return True, raw_kid

    def _build_verified_token(self, claims: "object") -> "VerifiedToken | None":
        if not isinstance(claims, dict):
            return None
        raw_sub = claims.get("sub")
        raw_exp = claims.get("exp")
        audience = _parse_audience_claim(claims.get("aud"))
        if not isinstance(raw_sub, str) or not raw_sub.strip():
            return None
        if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)) or not math.isfinite(raw_exp):
            return None
        if audience is None:
            return None
        raw_iss = claims.get("iss")
        issuer = raw_iss if isinstance(raw_iss, str) else self._issuer
        return VerifiedToken(
            subject=raw_sub,
            client_id=_extract_client_id(claims),
            scopes=_extract_scopes(claims),
            issuer=issuer,
            audience=audience,
            expires_at=int(raw_exp),
            claims=claims,
        )

    async def verify_token(self, token: "str") -> "VerifiedToken | None":
        """Verify a JWT bearer token signature and standard claims (`exp`, `iss`, `aud`, `sub`).

        Args:
            token: Compact JWS bearer token string extracted from the `Authorization` header.

        Returns:
            A `VerifiedToken` when signature verification and claim checks succeed;
            otherwise `None`.
        """
        if not isinstance(token, str) or not token.strip():
            return None

        header_ok, kid = self._read_unverified_kid(token)
        if not header_ok:
            return None

        signing_key = (
            self._static_public_key if self._static_public_key is not None else await self._resolve_jwks_key(kid)
        )
        if signing_key is None:
            return None

        try:
            claims = self._jwt.decode(
                token,
                signing_key,
                algorithms=list(self._algorithms),
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway_seconds,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except (self._jwt.PyJWTError, TypeError, ValueError):
            return None

        return self._build_verified_token(claims)

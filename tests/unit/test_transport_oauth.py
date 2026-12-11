"""Unit tests for client-side `OAuthClientProvider`, discovery, PKCE S256, DCR/CIMD, and token refresh."""

import asyncio
import base64
import hashlib
import socket
import time
import urllib.parse
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from litestar.stores.memory import MemoryStore

from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError
from litestar_mcp.mcp.transports.oauth import (
    AuthorizationHandler,
    LitestarStoreOAuthTokenStorage,
    MemoryOAuthTokenStorage,
    OAuthClientConfig,
    OAuthClientError,
    OAuthClientProvider,
    OAuthTokenSet,
    OAuthTokenStorage,
    generate_pkce_s256,
    parse_www_authenticate_bearer,
)
from litestar_mcp.mcp.transports.streamable_http import StreamableHTTPTransport

if TYPE_CHECKING:
    from collections.abc import Callable


def _s256_challenge(verifier: str) -> str:
    """Compute the RFC 7636 S256 code challenge for `verifier`."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _parse_form_body(request: httpx2.Request) -> dict[str, str]:
    """Decode an `application/x-www-form-urlencoded` request body into a single-value dict."""
    parsed = urllib.parse.parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items() if values}


def _json_response(status_code: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> httpx2.Response:
    """Build an `httpx2.Response` containing UTF-8 JSON bytes encoded via `encode_json`."""
    merged_headers = {"content-type": "application/json"}
    if headers:
        merged_headers.update(headers)
    return httpx2.Response(status_code, content=encode_json(payload), headers=merged_headers)


@pytest.mark.parametrize(
    ("header_value", "expected"),
    [
        (
            'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource", scope="mcp:read mcp:write"',
            {
                "resource_metadata": "https://mcp.example.com/.well-known/oauth-protected-resource",
                "scope": "mcp:read mcp:write",
            },
        ),
        (
            'bEaReR ReSoUrCe_MeTaDaTa="https://mcp.example.com/prm", ERROR="insufficient_scope", Scope="admin"',
            {
                "resource_metadata": "https://mcp.example.com/prm",
                "error": "insufficient_scope",
                "scope": "admin",
            },
        ),
        (
            r'Bearer realm="a, b=c", error_description="Need \"admin\" \\ scope", scope="tools:write"',
            {
                "realm": "a, b=c",
                "error_description": 'Need "admin" \\ scope',
                "scope": "tools:write",
            },
        ),
        (
            "Bearer error=invalid_token, realm=mcp",
            {"error": "invalid_token", "realm": "mcp"},
        ),
        (
            'Basic realm="internal", Bearer resource_metadata="https://mcp.example.com/prm", scope="read"',
            {"resource_metadata": "https://mcp.example.com/prm", "scope": "read"},
        ),
        (
            'Bearer error="insufficient_scope", scope="write", Basic realm="fallback"',
            {"error": "insufficient_scope", "scope": "write"},
        ),
        (
            'Negotiate YWJj/ZGVm==, Bearer resource_metadata="https://mcp.example.com/prm"',
            {"resource_metadata": "https://mcp.example.com/prm"},
        ),
        (
            'Negotiate, Bearer scope="mcp:tools"',
            {"scope": "mcp:tools"},
        ),
        (
            'Bearer error="invalid_token", Bearer resource_metadata="https://mcp.example.com/prm"',
            {"error": "invalid_token", "resource_metadata": "https://mcp.example.com/prm"},
        ),
        ("Bearer", {}),
        ('Basic realm="only-basic"', {}),
        ("", {}),
        ("   ", {}),
    ],
)
def test_parse_www_authenticate_bearer_rfc9110_cases(header_value: str, expected: dict[str, str]) -> None:
    """`parse_www_authenticate_bearer` handles multi-challenge headers, case insensitivity, and escapes."""
    assert parse_www_authenticate_bearer(header_value) == expected


@pytest.mark.parametrize("length", [43, 64, 128])
def test_generate_pkce_s256_valid_lengths(length: int) -> None:
    """`generate_pkce_s256` generates valid verifiers and matching S256 Base64url challenges."""
    verifier, challenge = generate_pkce_s256(length)
    assert len(verifier) == length
    assert challenge == _s256_challenge(verifier)
    assert "=" not in challenge


@pytest.mark.parametrize("bad_length", [0, -1, 42, 129, True, False])
def test_generate_pkce_s256_rejects_out_of_range_lengths(bad_length: Any) -> None:
    """`generate_pkce_s256` rejects boolean or out-of-range verifier lengths."""
    with pytest.raises(ValueError, match="between 43 and 128"):
        generate_pkce_s256(bad_length)


def test_oauth_token_set_is_expired_and_skew_validation() -> None:
    """`OAuthTokenSet.is_expired` honors `expires_at`, skew window, and validates `skew_seconds`."""
    now = time.time()
    never_expires = OAuthTokenSet(access_token="test-token-placeholder")
    assert never_expires.is_expired() is False

    valid = OAuthTokenSet(access_token="test-token-placeholder", expires_at=now + 120.0)
    assert valid.is_expired(skew_seconds=30.0) is False

    within_skew = OAuthTokenSet(access_token="test-token-placeholder", expires_at=now + 10.0)
    assert within_skew.is_expired(skew_seconds=30.0) is True
    assert within_skew.is_expired(skew_seconds=0.0) is False

    expired = OAuthTokenSet(access_token="test-token-placeholder", expires_at=now - 5.0)
    assert expired.is_expired() is True

    with pytest.raises(ValueError, match="skew_seconds"):
        valid.is_expired(skew_seconds=-1.0)


@pytest.mark.asyncio
async def test_storage_implementations_and_single_writer_sha256_keys() -> None:
    """`MemoryOAuthTokenStorage` and `LitestarStoreOAuthTokenStorage` persist tokens and DCR metadata with TTLs."""
    server_key = "https://mcp.example.com/mcp"
    digest = hashlib.sha256(server_key.encode()).hexdigest()

    memory_storage = MemoryOAuthTokenStorage()
    assert isinstance(memory_storage, OAuthTokenStorage)
    tokens = OAuthTokenSet(
        access_token="test-token-placeholder-mem",
        refresh_token="test-token-placeholder-refresh",
        expires_at=time.time() + 600.0,
        scope="mcp:read",
    )
    await memory_storage.set_tokens(server_key, tokens, expires_in=300)
    assert await memory_storage.get_tokens(server_key) == tokens
    await memory_storage.set_client_registration(server_key, {"client_id": "mem-client"}, expires_in=600)
    reg_copy = await memory_storage.get_client_registration(server_key)
    assert reg_copy is not None
    assert reg_copy == {"client_id": "mem-client"}
    reg_copy["client_id"] = "mutated"
    assert await memory_storage.get_client_registration(server_key) == {"client_id": "mem-client"}
    await memory_storage.delete_tokens(server_key)
    assert await memory_storage.get_tokens(server_key) is None

    raw_store = MemoryStore()
    store_storage = LitestarStoreOAuthTokenStorage(raw_store, key_prefix="custom-oauth")
    assert isinstance(store_storage, OAuthTokenStorage)

    await store_storage.set_tokens(server_key, tokens, expires_in=900)
    await store_storage.set_client_registration(server_key, {"client_id": "store-client"}, expires_in=1800)

    tok_key = f"custom-oauth:tok:{digest}"
    reg_key = f"custom-oauth:reg:{digest}"
    assert await raw_store.exists(tok_key) is True
    assert await raw_store.exists(reg_key) is True
    tok_ttl = await raw_store.expires_in(tok_key)
    reg_ttl = await raw_store.expires_in(reg_key)
    assert isinstance(tok_ttl, int) and 850 <= tok_ttl <= 900
    assert isinstance(reg_ttl, int) and 1750 <= reg_ttl <= 1800

    assert await store_storage.get_tokens(server_key) == tokens
    assert await store_storage.get_client_registration(server_key) == {"client_id": "store-client"}

    await raw_store.set(tok_key, b"not-valid-json", expires_in=60)
    assert await store_storage.get_tokens(server_key) is None
    await raw_store.set(reg_key, b"[]", expires_in=60)
    assert await store_storage.get_client_registration(server_key) is None

    await store_storage.delete_tokens(server_key)
    assert await raw_store.exists(tok_key) is False


def _build_full_flow_handler(
    *,
    issuer: str,
    resource_url: str,
    prm_url: str,
    as_meta_url: str,
    register_url: str,
    authorize_url: str,
    token_url: str,
    expected_access_token: str,
    expected_refresh_token: str,
    issued_challenges: dict[str, str],
    recorded_dcr_payloads: list[dict[str, Any]],
    recorded_token_forms: list[dict[str, str]],
    resource_auth_headers: list[str | None],
) -> "Callable[[httpx2.Request], httpx2.Response]":
    """Build a stateful `MockTransport` handler implementing RFC 9728, RFC 8414, DCR, and PKCE S256."""

    def _handle_resource(request: httpx2.Request) -> httpx2.Response:
        auth_header = request.headers.get("authorization")
        resource_auth_headers.append(auth_header)
        if auth_header != f"Bearer {expected_access_token}":
            return _json_response(
                401,
                {"error": "unauthorized"},
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{prm_url}", scope="mcp:read"'},
            )
        return _json_response(200, {"jsonrpc": "2.0", "id": "1", "result": {"tools": [{"name": "ping"}]}})

    def _handle_dcr(request: httpx2.Request) -> httpx2.Response:
        recorded_dcr_payloads.append(decode_json(request.content))
        return _json_response(201, {"client_id": "dcr-client-123", "token_endpoint_auth_method": "none"})

    def _handle_token(request: httpx2.Request) -> httpx2.Response:
        form = _parse_form_body(request)
        recorded_token_forms.append(form)
        assert form["grant_type"] == "authorization_code"
        assert form["client_id"] == "dcr-client-123"
        assert "client_secret" not in form
        assert form["resource"] == resource_url
        assert form["redirect_uri"] == "http://127.0.0.1:8765/callback"
        assert _s256_challenge(form["code_verifier"]) == issued_challenges[form["code"]]
        return _json_response(
            200,
            {
                "access_token": expected_access_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": expected_refresh_token,
                "scope": "mcp:read",
            },
        )

    routes: dict[str, Callable[[httpx2.Request], httpx2.Response]] = {
        resource_url: _handle_resource,
        prm_url: lambda _req: _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]}),
        as_meta_url: lambda _req: _json_response(
            200,
            {
                "issuer": issuer,
                "authorization_endpoint": authorize_url,
                "token_endpoint": token_url,
                "registration_endpoint": register_url,
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True,
            },
        ),
        register_url: _handle_dcr,
        token_url: _handle_token,
    }

    def _handler(request: httpx2.Request) -> httpx2.Response:
        route = routes.get(str(request.url))
        if route is None:
            return _json_response(404, {"error": "not_found"})
        return route(request)

    return _handler


@pytest.mark.asyncio
async def test_full_oauth_discovery_dcr_pkce_and_retry_end_to_end() -> None:
    """Full RFC 9728 -> RFC 8414 -> RFC 7591 DCR -> PKCE S256 -> token exchange -> 401 retry succeeds."""
    issuer = "https://auth.example.com/tenant1"
    resource_url = "https://mcp.example.com/mcp"
    authorize_url = "https://auth.example.com/tenant1/authorize"

    issued_challenges: dict[str, str] = {}
    recorded_dcr_payloads: list[dict[str, Any]] = []
    recorded_token_forms: list[dict[str, str]] = []
    resource_auth_headers: list[str | None] = []
    expected_access_token = "test-token-placeholder-access-1"
    expected_refresh_token = "test-token-placeholder-refresh-1"

    handler = _build_full_flow_handler(
        issuer=issuer,
        resource_url=resource_url,
        prm_url="https://mcp.example.com/.well-known/oauth-protected-resource/mcp",
        as_meta_url="https://auth.example.com/.well-known/oauth-authorization-server/tenant1",
        register_url="https://auth.example.com/tenant1/register",
        authorize_url=authorize_url,
        token_url="https://auth.example.com/tenant1/token",
        expected_access_token=expected_access_token,
        expected_refresh_token=expected_refresh_token,
        issued_challenges=issued_challenges,
        recorded_dcr_payloads=recorded_dcr_payloads,
        recorded_token_forms=recorded_token_forms,
        resource_auth_headers=resource_auth_headers,
    )

    async def _authorize(auth_url: str) -> str:
        parsed = urllib.parse.urlsplit(auth_url)
        params = urllib.parse.parse_qs(parsed.query)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == authorize_url
        assert params["response_type"] == ["code"]
        assert params["client_id"] == ["dcr-client-123"]
        assert params["redirect_uri"] == ["http://127.0.0.1:8765/callback"]
        assert params["code_challenge_method"] == ["S256"]
        assert params["resource"] == [resource_url]
        assert params["scope"] == ["mcp:read"]
        state = params["state"][0]
        assert len(state) >= 32
        code = "auth-code-xyz"
        issued_challenges[code] = params["code_challenge"][0]
        query = urllib.parse.urlencode({"code": code, "state": state, "iss": issuer})
        return f"http://127.0.0.1:8765/callback?{query}"

    memory_store = MemoryStore()
    mock_transport = httpx2.MockTransport(handler)
    provider = OAuthClientProvider(
        storage=memory_store,
        authorization_handler=_authorize,
        transport=mock_transport,
    )
    assert isinstance(provider.storage, LitestarStoreOAuthTokenStorage)

    async with provider, httpx2.AsyncClient(auth=provider, transport=mock_transport) as client:
        first_resp = await client.post(resource_url, content=encode_json({"jsonrpc": "2.0", "id": "1"}))
        assert first_resp.status_code == 200
        second_resp = await client.post(resource_url, content=encode_json({"jsonrpc": "2.0", "id": "2"}))
        assert second_resp.status_code == 200

    assert resource_auth_headers == [None, f"Bearer {expected_access_token}", f"Bearer {expected_access_token}"]
    assert recorded_dcr_payloads == [
        {
            "client_name": "litestar-mcp-client",
            "redirect_uris": ["http://127.0.0.1:8765/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
    ]
    assert len(recorded_token_forms) == 1

    persisted_tokens = await provider.storage.get_tokens(resource_url)
    assert persisted_tokens is not None
    assert persisted_tokens.access_token == expected_access_token
    assert persisted_tokens.refresh_token == expected_refresh_token
    assert persisted_tokens.scope == "mcp:read"

    persisted_reg = await provider.storage.get_client_registration(resource_url)
    assert persisted_reg is not None
    assert persisted_reg["client_id"] == "dcr-client-123"


@pytest.mark.asyncio
async def test_oauth_provider_integrates_with_streamable_http_transport() -> None:
    """`OAuthClientProvider` plugs directly into `StreamableHTTPTransport(auth=...)`."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    expected_token = "test-token-placeholder-transport"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == resource_url:
            if request.headers.get("authorization") != f"Bearer {expected_token}":
                return _json_response(
                    401,
                    {"error": "unauthorized"},
                    headers={
                        "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"',
                    },
                )
            return _json_response(200, {"jsonrpc": "2.0", "id": "1", "result": {"tools": [{"name": "status"}]}})
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(200, {"access_token": expected_token, "expires_in": 3600})
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=ok&state={state}&iss={urllib.parse.quote(issuer, safe='')}"

    mock_transport = httpx2.MockTransport(_handler)
    async with (
        OAuthClientProvider(
            OAuthClientConfig(client_id="static-mcp-client"),
            authorization_handler=_authorize,
            transport=mock_transport,
        ) as auth,
        StreamableHTTPTransport(resource_url, auth=auth, transport=mock_transport) as transport,
    ):
        tools = await transport.list_tools()

    assert tools == [{"name": "status"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("as_metadata_hit_index", "expected_as_urls"),
    [
        (
            0,
            ["https://auth.example.com/.well-known/oauth-authorization-server/org/t1"],
        ),
        (
            1,
            [
                "https://auth.example.com/.well-known/oauth-authorization-server/org/t1",
                "https://auth.example.com/.well-known/openid-configuration/org/t1",
            ],
        ),
        (
            2,
            [
                "https://auth.example.com/.well-known/oauth-authorization-server/org/t1",
                "https://auth.example.com/.well-known/openid-configuration/org/t1",
                "https://auth.example.com/org/t1/.well-known/openid-configuration",
            ],
        ),
    ],
)
async def test_discovery_well_known_fallback_and_rfc8414_order(
    as_metadata_hit_index: int,
    expected_as_urls: list[str],
) -> None:
    """Discovery falls back across RFC 9728 PRM paths and RFC 8414/OIDC path-insertion URLs in order."""
    issuer = "https://auth.example.com/org/t1"
    resource_url = "https://mcp.example.com/v2/mcp"
    prm_candidates = [
        "https://mcp.example.com/.well-known/oauth-protected-resource/v2/mcp",
        "https://mcp.example.com/.well-known/oauth-protected-resource",
    ]
    as_candidates = [
        "https://auth.example.com/.well-known/oauth-authorization-server/org/t1",
        "https://auth.example.com/.well-known/openid-configuration/org/t1",
        "https://auth.example.com/org/t1/.well-known/openid-configuration",
    ]
    requested_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == prm_candidates[0]:
            return _json_response(404, {"error": "not_found"})
        if url == prm_candidates[1]:
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == as_candidates[as_metadata_hit_index]:
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/org/t1/authorize",
                    "token_endpoint": "https://auth.example.com/org/t1/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/org/t1/token":
            return _json_response(200, {"access_token": "test-token-placeholder-oidc", "expires_in": 600})
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=abc&state={state}"

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="client-oidc"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        token = await provider.get_access_token(f"{resource_url}?cursor=1#frag")

    assert token == "test-token-placeholder-oidc"
    assert requested_urls == [
        *prm_candidates,
        *expected_as_urls,
        "https://auth.example.com/org/t1/token",
    ]


@pytest.mark.asyncio
async def test_cimd_mode_skips_dcr_and_sends_https_client_id() -> None:
    """`use_cimd=True` with an HTTPS URL `client_id` skips DCR and sends CIMD `client_id` on authorize and token."""
    cimd_client_id = "https://client-app.example.org/oauth/client-metadata.json"
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    dcr_calls = 0
    observed_auth_client_ids: list[str] = []
    observed_token_forms: list[dict[str, str]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal dcr_calls
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "registration_endpoint": "https://auth.example.com/register",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/register":
            dcr_calls += 1
            return _json_response(201, {"client_id": "should-never-be-called"})
        if url == "https://auth.example.com/token":
            form = _parse_form_body(request)
            observed_token_forms.append(form)
            return _json_response(200, {"access_token": "test-token-placeholder-cimd", "expires_in": 3600})
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
        observed_auth_client_ids.append(params["client_id"][0])
        state = params["state"][0]
        return f"http://127.0.0.1:8765/callback?code=cimd-code&state={state}"

    config = OAuthClientConfig(use_cimd=True, client_id=cimd_client_id)
    async with OAuthClientProvider(
        config,
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        token = await provider.get_access_token(resource_url)

    assert token == "test-token-placeholder-cimd"
    assert dcr_calls == 0
    assert observed_auth_client_ids == [cimd_client_id]
    assert len(observed_token_forms) == 1
    assert observed_token_forms[0]["client_id"] == cimd_client_id
    assert "client_secret" not in observed_token_forms[0]
    assert observed_token_forms[0]["resource"] == resource_url


@pytest.mark.parametrize(
    ("bad_client_id", "expected_exc"),
    [
        ("http://client.example.org/oauth/client.json", URLPolicyError),
        ("https://169.254.169.254/oauth/client.json", URLPolicyError),
        ("https://user:pass@client.example.org/oauth/client.json", URLPolicyError),
        ("https://client.example.org/oauth/client.json#frag", URLPolicyError),
        ("https://client.example.org/", OAuthClientError),
        ("https://client.example.org", OAuthClientError),
        ("https://client.example.org/oauth/../client.json", OAuthClientError),
        (None, OAuthClientError),
        ("", OAuthClientError),
    ],
)
def test_cimd_mode_rejects_invalid_client_id(bad_client_id: str | None, expected_exc: type[Exception]) -> None:
    """`OAuthClientProvider` fails fast when `use_cimd=True` receives a non-HTTPS, private, or pathless `client_id`."""
    config = OAuthClientConfig(use_cimd=True, client_id=bad_client_id)
    with pytest.raises(expected_exc):
        OAuthClientProvider(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_method", ["client_secret_basic", "client_secret_post"])
async def test_confidential_client_token_endpoint_auth_methods(auth_method: str) -> None:
    """Confidential clients authenticate at `token_endpoint` using HTTP Basic or form body per AS metadata."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    observed_auth_headers: list[str | None] = []
    observed_forms: list[dict[str, str]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "token_endpoint_auth_methods_supported": [auth_method],
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            observed_auth_headers.append(request.headers.get("authorization"))
            observed_forms.append(_parse_form_body(request))
            return _json_response(200, {"access_token": "test-token-placeholder-conf", "expires_in": 3600})
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=conf-code&state={state}"

    config = OAuthClientConfig(
        client_id="conf-client",
        client_secret="test-token-placeholder-secret",
    )
    async with OAuthClientProvider(
        config,
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        token = await provider.get_access_token(resource_url)

    assert token == "test-token-placeholder-conf"
    assert len(observed_forms) == 1
    if auth_method == "client_secret_basic":
        expected_b64 = base64.b64encode(b"conf-client:test-token-placeholder-secret").decode("ascii")
        assert observed_auth_headers == [f"Basic {expected_b64}"]
        assert "client_secret" not in observed_forms[0]
        assert "client_id" not in observed_forms[0]
    else:
        assert observed_auth_headers == [None]
        assert observed_forms[0]["client_id"] == "conf-client"
        assert observed_forms[0]["client_secret"] == "test-token-placeholder-secret"


@pytest.mark.asyncio
async def test_refresh_token_rotation_and_concurrency_serialization() -> None:
    """Two simultaneous expired requests trigger only one `grant_type=refresh_token` call and persist rotated tokens."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    refresh_calls = 0
    refresh_forms: list[dict[str, str]] = []
    resource_headers: list[str | None] = []
    rotated_access = "test-token-placeholder-rotated-access"
    rotated_refresh = "test-token-placeholder-rotated-refresh"

    async def _async_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal refresh_calls
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            refresh_calls += 1
            refresh_forms.append(_parse_form_body(request))
            await asyncio.sleep(0.05)
            return _json_response(
                200,
                {
                    "access_token": rotated_access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": rotated_refresh,
                    "scope": "mcp:read",
                },
            )
        if url == resource_url:
            auth_header = request.headers.get("authorization")
            resource_headers.append(auth_header)
            if auth_header == f"Bearer {rotated_access}":
                return _json_response(200, {"ok": True})
            return _json_response(401, {"error": "invalid_token"})
        return _json_response(404, {"error": "not_found"})

    raw_store = MemoryStore()
    storage = LitestarStoreOAuthTokenStorage(raw_store)
    await storage.set_client_registration(
        resource_url,
        {"client_id": "persisted-dcr-client", "token_endpoint_auth_method": "none"},
        expires_in=3600,
    )
    await storage.set_tokens(
        resource_url,
        OAuthTokenSet(
            access_token="test-token-placeholder-expired",
            refresh_token="test-token-placeholder-old-refresh",
            expires_at=time.time() - 120.0,
            scope="mcp:read",
        ),
        expires_in=3600,
    )

    mock_transport = httpx2.MockTransport(_async_handler)
    async with (
        OAuthClientProvider(
            storage=storage,
            authorization_handler=None,
            transport=mock_transport,
        ) as provider,
        httpx2.AsyncClient(auth=provider, transport=mock_transport) as client,
    ):
        resp_a, resp_b = await asyncio.gather(
            client.get(resource_url),
            client.get(resource_url),
        )

    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
    assert refresh_calls == 1
    assert len(refresh_forms) == 1
    assert refresh_forms[0]["grant_type"] == "refresh_token"
    assert refresh_forms[0]["refresh_token"] == "test-token-placeholder-old-refresh"
    assert refresh_forms[0]["client_id"] == "persisted-dcr-client"
    assert refresh_forms[0]["resource"] == resource_url
    assert resource_headers == [f"Bearer {rotated_access}", f"Bearer {rotated_access}"]

    stored = await storage.get_tokens(resource_url)
    assert stored is not None
    assert stored.access_token == rotated_access
    assert stored.refresh_token == rotated_refresh
    assert stored.scope == "mcp:read"


@pytest.mark.asyncio
async def test_refresh_preserves_existing_refresh_token_when_omitted_by_server() -> None:
    """When a refresh response omits `refresh_token`, the existing refresh token is retained."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(200, {"access_token": "test-token-placeholder-renewed", "expires_in": 300})
        return _json_response(404, {"error": "not_found"})

    storage = MemoryOAuthTokenStorage()
    await storage.set_tokens(
        resource_url,
        OAuthTokenSet(
            access_token="test-token-placeholder-stale",
            refresh_token="test-token-placeholder-kept-refresh",
            expires_at=time.time() - 60.0,
            scope="mcp:read",
        ),
    )

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="static-client"),
        storage=storage,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        token = await provider.get_access_token(resource_url)

    assert token == "test-token-placeholder-renewed"
    stored = await storage.get_tokens(resource_url)
    assert stored is not None
    assert stored.refresh_token == "test-token-placeholder-kept-refresh"


@pytest.mark.asyncio
async def test_403_insufficient_scope_step_up_merges_scopes_and_retries_once() -> None:
    """HTTP `403` with `error="insufficient_scope"` triggers one re-auth with merged scopes and succeeds."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    observed_authorize_scopes: list[str] = []
    resource_attempts = 0
    stepped_token = "test-token-placeholder-admin"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal resource_attempts
        url = str(request.url)
        if url == resource_url:
            resource_attempts += 1
            if request.headers.get("authorization") != f"Bearer {stepped_token}":
                return _json_response(
                    403,
                    {"error": "insufficient_scope"},
                    headers={
                        "WWW-Authenticate": 'Bearer error="insufficient_scope", scope="tools:write"',
                    },
                )
            return _json_response(200, {"status": "granted"})
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(
                200,
                {
                    "access_token": stepped_token,
                    "expires_in": 3600,
                    "scope": "tools:read tools:write",
                },
            )
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
        observed_authorize_scopes.append(params["scope"][0])
        state = params["state"][0]
        return f"http://127.0.0.1:8765/callback?code=step-up&state={state}"

    storage = MemoryOAuthTokenStorage()
    await storage.set_tokens(
        resource_url,
        OAuthTokenSet(
            access_token="test-token-placeholder-readonly",
            refresh_token="test-token-placeholder-refresh",
            expires_at=time.time() + 3600.0,
            scope="tools:read",
        ),
    )

    mock_transport = httpx2.MockTransport(_handler)
    async with (
        OAuthClientProvider(
            OAuthClientConfig(client_id="step-up-client"),
            storage=storage,
            authorization_handler=_authorize,
            transport=mock_transport,
        ) as provider,
        httpx2.AsyncClient(auth=provider, transport=mock_transport) as client,
    ):
        response = await client.get(resource_url)

    assert response.status_code == 200
    assert resource_attempts == 2
    assert observed_authorize_scopes == ["tools:read tools:write"]
    updated = await storage.get_tokens(resource_url)
    assert updated is not None
    assert updated.access_token == stepped_token
    assert updated.scope == "tools:read tools:write"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "www_auth_header", "expected_attempts"),
    [
        (
            401,
            'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"',
            2,
        ),
        (
            403,
            'Bearer error="insufficient_scope", scope="tools:admin"',
            2,
        ),
        (
            403,
            'Bearer error="forbidden_other"',
            1,
        ),
        (
            403,
            'Bearer error="insufficient_scope", scope=""',
            1,
        ),
        (
            403,
            None,
            1,
        ),
    ],
)
async def test_auth_flow_bounded_retry_prevents_infinite_loops(
    status_code: int,
    www_auth_header: str | None,
    expected_attempts: int,
) -> None:
    """Repeated `401` and `403 insufficient_scope` retry at most once, while non-step-up `403` never retries."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"
    attempts = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        url = str(request.url)
        if url == resource_url:
            attempts += 1
            headers = {"WWW-Authenticate": www_auth_header} if www_auth_header is not None else None
            return _json_response(status_code, {"error": "denied"}, headers=headers)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(
                200,
                {"access_token": f"test-token-placeholder-attempt-{attempts}", "expires_in": 3600},
            )
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=retry-code&state={state}"

    mock_transport = httpx2.MockTransport(_handler)
    async with (
        OAuthClientProvider(
            OAuthClientConfig(client_id="loop-guard-client"),
            authorization_handler=_authorize,
            transport=mock_transport,
        ) as provider,
        httpx2.AsyncClient(auth=provider, transport=mock_transport) as client,
    ):
        response = await client.get(resource_url)

    assert response.status_code == status_code
    assert attempts == expected_attempts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_exc", "match_pattern"),
    [
        ("state_mismatch", OAuthClientError, "state"),
        ("missing_state", OAuthClientError, "state"),
        ("callback_error", OAuthClientError, "access_denied"),
        ("rfc9207_iss_mismatch", OAuthClientError, "issuer mismatch"),
        ("rfc9207_missing_iss_when_advertised", OAuthClientError, "RFC 9207"),
        ("as_metadata_issuer_mismatch", OAuthClientError, "issuer mismatch"),
        ("ssrf_resource_metadata_imds", URLPolicyError, "https"),
        ("ssrf_resource_metadata_https_imds", URLPolicyError, "disallowed IP"),
        ("ssrf_token_endpoint_private_ip", URLPolicyError, "disallowed IP"),
        ("ssrf_authorize_endpoint_http", URLPolicyError, "https"),
        ("ssrf_dcr_endpoint_loopback", URLPolicyError, "disallowed IP"),
        ("redirect_on_discovery", URLPolicyError, "redirect"),
        ("missing_authorization_handler", OAuthClientError, "authorization_handler"),
    ],
)
async def test_security_failure_matrix(
    scenario: str,
    expected_exc: type[Exception],
    match_pattern: str,
) -> None:
    """Reject tampered state, RFC 9207/8414 issuer mismatches, SSRF metadata/endpoints, redirects, and missing handler."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    www_auth: str | None = None
    if scenario == "ssrf_resource_metadata_imds":
        www_auth = 'Bearer resource_metadata="http://169.254.169.254/latest/meta-data/"'
    elif scenario == "ssrf_resource_metadata_https_imds":
        www_auth = 'Bearer resource_metadata="https://169.254.169.254/meta"'

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            if scenario == "redirect_on_discovery":
                return httpx2.Response(302, headers={"location": "http://169.254.169.254/latest"})
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            as_doc: dict[str, Any] = {
                "issuer": "https://evil.example.com" if scenario == "as_metadata_issuer_mismatch" else issuer,
                "authorization_endpoint": (
                    "http://auth.example.com/authorize"
                    if scenario == "ssrf_authorize_endpoint_http"
                    else "https://auth.example.com/authorize"
                ),
                "token_endpoint": (
                    "https://10.0.0.1/token"
                    if scenario == "ssrf_token_endpoint_private_ip"
                    else "https://auth.example.com/token"
                ),
                "registration_endpoint": (
                    "https://127.0.0.1/register"
                    if scenario == "ssrf_dcr_endpoint_loopback"
                    else "https://auth.example.com/register"
                ),
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": scenario == "rfc9207_missing_iss_when_advertised",
            }
            return _json_response(200, as_doc)
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        if scenario == "state_mismatch":
            return "http://127.0.0.1:8765/callback?code=c1&state=wrong-state"
        if scenario == "missing_state":
            return "http://127.0.0.1:8765/callback?code=c1"
        if scenario == "callback_error":
            return f"http://127.0.0.1:8765/callback?error=access_denied&error_description=denied&state={state}"
        if scenario == "rfc9207_iss_mismatch":
            return f"http://127.0.0.1:8765/callback?code=c1&state={state}&iss=https://attacker.example.com"
        if scenario == "rfc9207_missing_iss_when_advertised":
            return f"http://127.0.0.1:8765/callback?code=c1&state={state}"
        return f"http://127.0.0.1:8765/callback?code=c1&state={state}&iss={urllib.parse.quote(issuer, safe='')}"

    use_dcr = scenario == "ssrf_dcr_endpoint_loopback"
    config = OAuthClientConfig(client_id=None if use_dcr else "sec-client")
    auth_cb: AuthorizationHandler | None = None if scenario == "missing_authorization_handler" else _authorize

    async with OAuthClientProvider(
        config,
        authorization_handler=auth_cb,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(expected_exc, match=match_pattern):
            await provider.get_access_token(resource_url, www_authenticate=www_auth)


@pytest.mark.asyncio
async def test_live_dns_rebinding_rejected_when_no_transport_or_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """When `transport is None` and `http_client is None`, DNS resolution to private IPs raises `URLPolicyError`."""

    def _fake_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    async with OAuthClientProvider(OAuthClientConfig(client_id="dns-client")) as provider:
        with pytest.raises(URLPolicyError, match="disallowed IP"):
            await provider.get_access_token("https://rebind.example.test/mcp")


@pytest.mark.asyncio
async def test_provider_close_respects_caller_owned_http_client() -> None:
    """`OAuthClientProvider.close()` closes internally created clients but leaves caller-supplied `http_client` open."""
    mock_transport = httpx2.MockTransport(lambda _req: _json_response(404, {"error": "not_found"}))
    caller_client = httpx2.AsyncClient(transport=mock_transport)
    try:
        provider_with_caller = OAuthClientProvider(http_client=caller_client)
        assert provider_with_caller._get_http_client() is caller_client
        await provider_with_caller.close()
        assert caller_client.is_closed is False
    finally:
        await caller_client.aclose()

    provider_owned = OAuthClientProvider(transport=mock_transport)
    owned_initially_none = provider_owned._owned_http_client is None
    assert owned_initially_none
    created_client = provider_owned._get_http_client()
    assert created_client.follow_redirects is False
    assert created_client.is_closed is False
    await provider_owned.close()
    assert created_client.is_closed is True


@pytest.mark.parametrize(
    ("kwargs", "expected_exc"),
    [
        ({"config": "not-a-config"}, TypeError),
        ({"storage": "not-a-storage"}, TypeError),
        ({"authorization_handler": "not-callable"}, TypeError),
    ],
)
def test_provider_constructor_type_validation(kwargs: dict[str, Any], expected_exc: type[Exception]) -> None:
    """`OAuthClientProvider` rejects invalid config, storage, and authorization_handler types."""
    with pytest.raises(expected_exc):
        OAuthClientProvider(**kwargs)


@pytest.mark.asyncio
async def test_provider_rejects_both_http_client_and_transport() -> None:
    """`OAuthClientProvider` rejects mutually exclusive `http_client` and `transport` arguments."""
    mock_transport = httpx2.MockTransport(lambda _req: _json_response(200, {}))
    custom_client = httpx2.AsyncClient(transport=mock_transport)
    try:
        with pytest.raises(ValueError, match="Cannot provide both"):
            OAuthClientProvider(http_client=custom_client, transport=mock_transport)
    finally:
        await custom_client.aclose()


@pytest.mark.parametrize(
    ("config_kwargs", "expected_exc"),
    [
        ({"redirect_uri": ""}, ValueError),
        ({"redirect_uri": "http://127.0.0.1/cb\r\n"}, ValueError),
        ({"client_name": "   "}, ValueError),
        ({"token_skew_seconds": -1.0}, ValueError),
        ({"token_ttl_seconds": 0}, ValueError),
        ({"registration_ttl_seconds": False}, ValueError),
        ({"timeout": 0.0}, ValueError),
        ({"timeout": float("nan")}, ValueError),
        ({"url_policy": "not-a-policy"}, TypeError),
    ],
)
def test_oauth_client_config_validation(config_kwargs: dict[str, Any], expected_exc: type[Exception]) -> None:
    """`OAuthClientConfig` rejects invalid timeouts, TTLs, redirect URIs, and policy types."""
    with pytest.raises(expected_exc):
        OAuthClientConfig(**config_kwargs)


@pytest.mark.asyncio
async def test_refresh_failure_deletes_stale_tokens_and_falls_back_or_raises() -> None:
    """Failed refresh deletes stale tokens and re-authorizes when a handler exists or raises otherwise."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            form = _parse_form_body(request)
            if form.get("grant_type") == "refresh_token":
                return _json_response(400, {"error": "invalid_grant", "error_description": "revoked"})
            return _json_response(200, {"access_token": "test-token-placeholder-reauth", "expires_in": 3600})
        return _json_response(404, {"error": "not_found"})

    stale_bundle = OAuthTokenSet(
        access_token="test-token-placeholder-expired",
        refresh_token="test-token-placeholder-revoked",
        expires_at=time.time() - 60.0,
    )

    storage_no_handler = MemoryOAuthTokenStorage()
    await storage_no_handler.set_tokens(resource_url, stale_bundle)
    async with OAuthClientProvider(
        OAuthClientConfig(client_id="client-a"),
        storage=storage_no_handler,
        authorization_handler=None,
        transport=httpx2.MockTransport(_handler),
    ) as provider_no_handler:
        with pytest.raises(OAuthClientError, match="invalid_grant"):
            await provider_no_handler.get_access_token(resource_url)
    assert await storage_no_handler.get_tokens(resource_url) is None

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=fresh&state={state}"

    storage_with_handler = MemoryOAuthTokenStorage()
    await storage_with_handler.set_tokens(resource_url, stale_bundle)
    async with OAuthClientProvider(
        OAuthClientConfig(client_id="client-a"),
        storage=storage_with_handler,
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider_with_handler:
        recovered = await provider_with_handler.get_access_token(resource_url)
    assert recovered == "test-token-placeholder-reauth"


@pytest.mark.asyncio
async def test_custom_outbound_url_policy_enforces_host_allowlist_on_discovery() -> None:
    """Custom `OutboundURLPolicy(allowed_hosts=...)` rejects discovery hosts outside the allowlist."""
    policy = OutboundURLPolicy(allowed_hosts=("mcp.example.com",), require_host_allowlist=True)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(
                200,
                {
                    "resource": "https://mcp.example.com/mcp",
                    "authorization_servers": ["https://unlisted-auth.example.com"],
                },
            )
        return _json_response(404, {"error": "not_found"})

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="allowlist-client", url_policy=policy),
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(URLPolicyError, match="not permitted by allowed_hosts"):
            await provider.get_access_token("https://mcp.example.com/mcp")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "match_pattern"),
    [
        ("network_error", "failed"),
        ("malformed_prm_json", "Failed to decode JSON"),
        ("non_object_prm_json", "Expected JSON object"),
        ("missing_authorization_servers", "authorization_servers"),
        ("missing_s256_pkce_support", "PKCE S256"),
        ("omitted_s256_pkce_support", "PKCE S256"),
        ("non_list_s256_pkce_support", "PKCE S256"),
        ("missing_registration_endpoint", "registration_endpoint"),
        ("dcr_http_error", "Dynamic Client Registration failed"),
        ("dcr_missing_client_id", "client_id"),
        ("token_missing_access_token", "access_token"),
        ("callback_empty_url", "callback URL"),
        ("callback_missing_code", "code"),
    ],
)
async def test_protocol_and_payload_error_matrix(case_name: str, match_pattern: str) -> None:
    """Malformed metadata, missing S256, DCR errors, network failures, and bad callbacks raise `OAuthClientError`."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    prm_responses: dict[str, httpx2.Response] = {
        "malformed_prm_json": httpx2.Response(200, content=b"{bad-json"),
        "non_object_prm_json": httpx2.Response(200, content=b"[]"),
        "missing_authorization_servers": _json_response(200, {"resource": resource_url, "authorization_servers": []}),
    }
    as_doc: dict[str, Any] = {
        "issuer": issuer,
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "code_challenge_methods_supported": ["S256"],
    }
    if case_name == "missing_s256_pkce_support":
        as_doc["code_challenge_methods_supported"] = ["plain"]
    elif case_name == "omitted_s256_pkce_support":
        as_doc.pop("code_challenge_methods_supported")
    elif case_name == "non_list_s256_pkce_support":
        as_doc["code_challenge_methods_supported"] = "S256"
    if case_name in {"dcr_http_error", "dcr_missing_client_id"}:
        as_doc["registration_endpoint"] = "https://auth.example.com/register"

    dcr_response = (
        _json_response(400, {"error": "invalid_client_metadata"})
        if case_name == "dcr_http_error"
        else _json_response(201, {"token_endpoint_auth_method": "none"})
    )
    route_responses: dict[str, httpx2.Response] = {
        "https://mcp.example.com/.well-known/oauth-protected-resource/mcp": prm_responses.get(
            case_name,
            _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]}),
        ),
        "https://auth.example.com/.well-known/oauth-authorization-server": _json_response(200, as_doc),
        "https://auth.example.com/register": dcr_response,
        "https://auth.example.com/token": _json_response(200, {"token_type": "Bearer"}),
    }

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if case_name == "network_error":
            msg = "connection dropped"
            raise httpx2.ConnectError(msg, request=request)
        return route_responses.get(str(request.url), _json_response(404, {"error": "not_found"}))

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        if case_name == "callback_empty_url":
            return "   "
        if case_name == "callback_missing_code":
            return f"http://127.0.0.1:8765/callback?state={state}"
        return f"http://127.0.0.1:8765/callback?code=ok&state={state}"

    use_dcr = case_name in {"missing_registration_endpoint", "dcr_http_error", "dcr_missing_client_id"}
    async with OAuthClientProvider(
        OAuthClientConfig(client_id=None if use_dcr else "err-client"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(OAuthClientError, match=match_pattern):
            await provider.get_access_token(resource_url)


@pytest.mark.parametrize(
    "bad_redirect_uri",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "vbscript:msgbox(1)",
        "/relative/callback",
        "http://app.example.com/callback",
        "http://10.0.0.1/callback",
        "http://127.0.0.1:8765/callback#frag",
        "https://user:pass@app.example.com/callback",
        "https:///callback",
        "myapp:",
    ],
)
def test_oauth_client_config_rejects_unsafe_redirect_uris(bad_redirect_uri: str) -> None:
    """`OAuthClientConfig` rejects unsafe schemes, non-loopback HTTP, fragments, userinfo, and relative URIs."""
    with pytest.raises(ValueError):
        OAuthClientConfig(redirect_uri=bad_redirect_uri)


@pytest.mark.parametrize(
    "valid_redirect_uri",
    [
        "http://127.0.0.1:8765/callback",
        "http://localhost:8080/oauth/callback",
        "http://[::1]:8080/callback",
        "https://app.example.com/oauth/callback",
        "myapp://callback",
        "com.example.app:/oauth2redirect",
    ],
)
def test_oauth_client_config_accepts_safe_redirect_uris(valid_redirect_uri: str) -> None:
    """`OAuthClientConfig` accepts HTTPS, loopback HTTP, and safe custom app schemes."""
    cfg = OAuthClientConfig(redirect_uri=valid_redirect_uri)
    assert cfg.redirect_uri == valid_redirect_uri


@pytest.mark.parametrize("bad_resource_url", ["", "   ", "ftp://mcp.example.com", "https://mcp.example.com\r\n"])
def test_oauth_client_config_rejects_invalid_resource_url(bad_resource_url: str) -> None:
    """`OAuthClientConfig` rejects non-HTTP(S) or whitespace-containing `resource_url` values."""
    with pytest.raises(ValueError):
        OAuthClientConfig(resource_url=bad_resource_url)


def test_oauth_secrets_redacted_in_repr() -> None:
    """`OAuthTokenSet.__repr__` and `OAuthClientConfig.__repr__` redact token and secret material."""
    tokens = OAuthTokenSet(
        access_token="secret-access-token-value",
        refresh_token="secret-refresh-token-value",
    )
    token_repr = repr(tokens)
    assert "secret-access-token-value" not in token_repr
    assert "secret-refresh-token-value" not in token_repr
    assert "'***'" in token_repr

    config = OAuthClientConfig(
        client_id="public-client-id",
        client_secret="secret-client-credential",
    )
    config_repr = repr(config)
    assert "secret-client-credential" not in config_repr
    assert "public-client-id" in config_repr
    assert "client_secret='***'" in config_repr

    public_config_repr = repr(OAuthClientConfig(client_id="public-only"))
    assert "client_secret=None" in public_config_repr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reserved_param", "reserved_value"),
    [
        ("response_type", "token"),
        ("client_id", "evil-client"),
        ("redirect_uri", "https://evil.example/cb"),
        ("scope", "admin"),
        ("state", "fixed-state"),
        ("code_challenge", "evil-challenge"),
        ("code_challenge_method", "plain"),
        ("resource", "https://evil.example/mcp"),
        ("Client_ID", "case-variant"),
    ],
)
async def test_authorize_endpoint_rejects_colliding_reserved_query_params(
    reserved_param: str,
    reserved_value: str,
) -> None:
    """`_authorize_interactively` rejects `authorization_endpoint` URLs containing reserved OAuth parameters."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"https://auth.example.com/authorize?{reserved_param}={reserved_value}",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        return auth_url

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="c1"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(OAuthClientError, match="reserved OAuth query parameter"):
            await provider.get_access_token(resource_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_template", "match_pattern"),
    [
        ("https://evil.example/callback?code=c&state={state}", "redirect_uri"),
        ("http://127.0.0.1:8765/wrong?code=c&state={state}", "redirect_uri"),
        ("http://127.0.0.1:9999/callback?code=c&state={state}", "redirect_uri"),
        ("http://127.0.0.1:8765/callback?code=c&state={state}#frag", "fragment"),
    ],
)
async def test_callback_url_validates_origin_path_and_fragment(
    callback_template: str,
    match_pattern: str,
) -> None:
    """`_authorize_interactively` rejects callback URLs that differ from `redirect_uri` or carry fragments."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return callback_template.format(state=state)

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="c1"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(OAuthClientError, match=match_pattern):
            await provider.get_access_token(resource_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prm_resource", "should_succeed"),
    [
        ("https://mcp.example.com/v2/mcp", True),
        ("https://mcp.example.com/v2", True),
        ("https://mcp.example.com/", True),
        ("https://mcp.example.com", True),
        (None, False),
        ("https://other.example.com/v2/mcp", False),
        ("https://mcp.example.com/other", False),
        ("https://mcp.example.com/v", False),
    ],
)
async def test_prm_resource_verification_rfc9728(
    prm_resource: str | None,
    should_succeed: bool,
) -> None:
    """RFC 9728 §3.3 requires PRM `resource` to match or be a same-origin path prefix of `server_key`."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/v2/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/v2/mcp":
            doc: dict[str, Any] = {"authorization_servers": [issuer]}
            if prm_resource is not None:
                doc["resource"] = prm_resource
            return _json_response(200, doc)
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(
                200,
                {"access_token": "test-token-placeholder-prm", "token_type": "bearer", "expires_in": 3600},
            )
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=ok&state={state}"

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="c1"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        if should_succeed:
            assert await provider.get_access_token(resource_url) == "test-token-placeholder-prm"
        else:
            with pytest.raises(OAuthClientError, match="resource"):
                await provider.get_access_token(resource_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_payload",
    [
        {"access_token": "tok\r\nInject: 1", "token_type": "Bearer"},
        {"access_token": "tok with space", "token_type": "Bearer"},
        {"access_token": "valid-tok", "token_type": "MAC"},
        {"access_token": "valid-tok", "token_type": "DPoP"},
        {"access_token": "valid-tok", "token_type": ""},
        {"access_token": "valid-tok", "token_type": 123},
    ],
)
async def test_parse_token_response_rejects_unsafe_tokens_and_non_bearer_types(
    token_payload: dict[str, Any],
) -> None:
    """Token parser rejects control/whitespace characters in `access_token` and non-Bearer `token_type`."""
    issuer = "https://auth.example.com"
    resource_url = "https://mcp.example.com/mcp"

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            return _json_response(200, {"resource": resource_url, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            return _json_response(200, token_payload)
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=ok&state={state}"

    async with OAuthClientProvider(
        OAuthClientConfig(client_id="c1"),
        authorization_handler=_authorize,
        transport=httpx2.MockTransport(_handler),
    ) as provider:
        with pytest.raises(OAuthClientError):
            await provider.get_access_token(resource_url)


@pytest.mark.asyncio
async def test_resource_url_pins_server_key_across_multi_endpoint_requests() -> None:
    """`OAuthClientConfig.resource_url` pins discovery, token storage, and `resource` across distinct URLs."""
    issuer = "https://auth.example.com"
    pinned_resource = "https://mcp.example.com/sse"
    sse_url = "https://mcp.example.com/sse"
    post_url = "https://mcp.example.com/messages?session=1"
    expected_token = "test-token-placeholder-pinned"
    token_forms: list[dict[str, str]] = []
    auth_calls = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url in {sse_url, post_url}:
            if request.headers.get("authorization") != f"Bearer {expected_token}":
                return _json_response(401, {"error": "unauthorized"})
            return _json_response(200, {"ok": True})
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/sse":
            return _json_response(200, {"resource": pinned_resource, "authorization_servers": [issuer]})
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return _json_response(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": "https://auth.example.com/authorize",
                    "token_endpoint": "https://auth.example.com/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url == "https://auth.example.com/token":
            token_forms.append(_parse_form_body(request))
            return _json_response(200, {"access_token": expected_token, "token_type": "Bearer", "expires_in": 3600})
        return _json_response(404, {"error": "not_found"})

    async def _authorize(auth_url: str) -> str:
        nonlocal auth_calls
        auth_calls += 1
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)["state"][0]
        return f"http://127.0.0.1:8765/callback?code=ok&state={state}"

    mock_transport = httpx2.MockTransport(_handler)
    async with (
        OAuthClientProvider(
            OAuthClientConfig(client_id="sse-client", resource_url="https://MCP.EXAMPLE.COM:443/sse?x=1#frag"),
            authorization_handler=_authorize,
            transport=mock_transport,
        ) as provider,
        httpx2.AsyncClient(auth=provider, transport=mock_transport) as client,
    ):
        resp_post = await client.post(post_url, content=b"{}")
        resp_sse = await client.get(sse_url)

    assert resp_post.status_code == 200
    assert resp_sse.status_code == 200
    assert auth_calls == 1
    assert len(token_forms) == 1
    assert token_forms[0]["resource"] == pinned_resource
    assert await provider.storage.get_tokens(pinned_resource) is not None

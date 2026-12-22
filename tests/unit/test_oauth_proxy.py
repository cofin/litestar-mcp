"""Unit tests for OAuthProxyConfig and OAuthProxyService (DCR, CIMD, Store, and PKCE S256)."""

import hashlib
import socket
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from litestar import Litestar
from litestar.stores.memory import MemoryStore
from litestar.testing import AsyncTestClient

from litestar_mcp import LitestarMCP, MCPConfig, OAuthAuthConfig, OAuthMetadataConfig, TokenInfoVerifier
from litestar_mcp.core.serialization import encode_json
from litestar_mcp.mcp.auth.providers import TokenEndpointAuthMethod, UpstreamOAuthProviderConfig, oidc_provider
from litestar_mcp.mcp.auth.proxy import (
    OAUTH_PROXY_STORE_NAME,
    OAuthProxyConfig,
    OAuthProxyError,
    OAuthProxyService,
    PendingAuthorization,
    ProxyAuthCode,
    RegisteredClient,
)
from litestar_mcp.mcp.auth.security import generate_pkce_pair, verify_pkce_s256
from tests.unit.conftest import mcp_envelope

_DEFAULT_AUTH_METHOD: TokenEndpointAuthMethod = "client_secret_post"


class _RecordingStore(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.set_calls: list[tuple[str, int | None]] = []

    async def set(self, key: str, value: str | bytes, expires_in: Any = None) -> None:
        self.set_calls.append((key, expires_in if isinstance(expires_in, int) else None))
        await super().set(key, value, expires_in=expires_in)


def _patch_dns(monkeypatch: pytest.MonkeyPatch, ip: str = "93.184.216.34") -> None:
    def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _make_upstream(
    *,
    auth_method: TokenEndpointAuthMethod = _DEFAULT_AUTH_METHOD,
    extra_authorize_params: dict[str, str] | None = None,
    scopes_supported: tuple[str, ...] = ("openid", "profile"),
) -> UpstreamOAuthProviderConfig:
    return UpstreamOAuthProviderConfig(
        name="upstream",
        issuer="https://idp.example.com",
        authorization_endpoint="https://idp.example.com/authorize",
        token_endpoint="https://idp.example.com/token",
        scopes_supported=scopes_supported,
        token_endpoint_auth_method=auth_method,
        extra_authorize_params=extra_authorize_params or {},
    )


def _make_proxy(
    *,
    upstream: UpstreamOAuthProviderConfig | None = None,
    http_client: httpx2.AsyncClient | None = None,
    store: MemoryStore | None = None,
    enable_dcr: bool = True,
    enable_cimd: bool = True,
    allow_loopback_redirects: bool = True,
    allowed_redirect_uris: tuple[str, ...] = (),
    allowed_redirect_hosts: tuple[str, ...] = (),
    max_cimd_bytes: int = 65_536,
    allow_insecure_http: bool = False,
    allow_private_networks: bool = False,
    base_url: str = "https://mcp.example.com",
    path_prefix: str = "/oauth",
) -> OAuthProxyService:
    config = OAuthProxyConfig(
        upstream=upstream or _make_upstream(),
        upstream_client_id="upstream-client-1",
        upstream_client_secret="test-token-placeholder",
        base_url=base_url,
        path_prefix=path_prefix,
        allowed_redirect_uris=allowed_redirect_uris,
        allowed_redirect_hosts=allowed_redirect_hosts,
        allow_loopback_redirects=allow_loopback_redirects,
        enable_dcr=enable_dcr,
        enable_cimd=enable_cimd,
        state_ttl_seconds=300,
        client_ttl_seconds=86_400,
        max_cimd_bytes=max_cimd_bytes,
        allow_insecure_http=allow_insecure_http,
        allow_private_networks=allow_private_networks,
        http_client=http_client,
    )
    return OAuthProxyService(config, store=store)


def _assert_upstream_token_request(
    req_headers: dict[str, str],
    req_form: dict[str, str],
    upstream_challenge: str,
    auth_method: TokenEndpointAuthMethod,
) -> None:
    assert req_headers.get("accept") == "application/json"
    assert req_form["grant_type"] == "authorization_code"
    assert req_form["code"] == "upstream-auth-code-1"
    assert req_form["redirect_uri"] == "https://mcp.example.com/oauth/callback"
    assert verify_pkce_s256(req_form["code_verifier"], upstream_challenge) is True
    if auth_method == "client_secret_basic":
        assert req_headers["authorization"].startswith("Basic ")
        assert "client_secret" not in req_form
    elif auth_method == "client_secret_post":
        assert req_form["client_id"] == "upstream-client-1"
        assert req_form["client_secret"] == "test-token-placeholder"
    else:
        assert req_form["client_id"] == "upstream-client-1"
        assert "client_secret" not in req_form


def test_oauth_proxy_store_name_and_error_serialization() -> None:
    assert OAUTH_PROXY_STORE_NAME == "litestar_mcp_oauth"
    err = OAuthProxyError("invalid_grant", "Code expired", status_code=400)
    assert err.status_code == 400
    assert err.to_dict() == {"error": "invalid_grant", "error_description": "Code expired"}


@pytest.mark.parametrize(
    ("enable_dcr", "enable_cimd", "scopes"),
    [
        (True, True, ("openid", "email")),
        (False, True, ("openid",)),
        (True, False, ()),
        (False, False, ("read:user",)),
    ],
)
def test_authorization_server_metadata_toggles_and_endpoints(
    enable_dcr: bool,
    enable_cimd: bool,
    scopes: tuple[str, ...],
) -> None:
    service = _make_proxy(
        upstream=_make_upstream(scopes_supported=scopes),
        enable_dcr=enable_dcr,
        enable_cimd=enable_cimd,
        base_url="https://mcp.example.com/",
        path_prefix="/oauth/",
    )
    metadata = service.authorization_server_metadata()

    assert metadata["issuer"] == "https://mcp.example.com"
    assert metadata["authorization_endpoint"] == "https://mcp.example.com/oauth/authorize"
    assert metadata["token_endpoint"] == "https://mcp.example.com/oauth/token"
    assert metadata["response_types_supported"] == ["code"]
    assert metadata["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert metadata["client_id_metadata_document_supported"] is enable_cimd
    if enable_dcr:
        assert metadata["registration_endpoint"] == "https://mcp.example.com/oauth/register"
    else:
        assert "registration_endpoint" not in metadata
    if scopes:
        assert metadata["scopes_supported"] == list(scopes)
    else:
        assert "scopes_supported" not in metadata


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"base_url": "http://mcp.example.com", "allow_insecure_http": False},
        {"base_url": "https://127.0.0.1:8443", "allow_insecure_http": False},
        {"base_url": "https://mcp.example.com?bad=1"},
        {"path_prefix": ""},
        {"path_prefix": "/"},
        {"path_prefix": "/oauth?x=1"},
        {"path_prefix": "/oauth#frag"},
        {"state_ttl_seconds": 0},
        {"state_ttl_seconds": -5},
        {"state_ttl_seconds": True},
        {"client_ttl_seconds": 0},
        {"client_ttl_seconds": False},
        {"max_cimd_bytes": 0},
        {"max_cimd_bytes": -1},
        {"max_cimd_bytes": True},
        {"upstream_client_id": "   "},
        {"allow_loopback_redirects": False, "allowed_redirect_uris": (), "allowed_redirect_hosts": ()},
        {"base_url": "http://169.254.169.254:8000", "allow_insecure_http": True, "allow_private_networks": False},
        {"base_url": "http://10.0.0.1:8000", "allow_insecure_http": True, "allow_private_networks": False},
        {"base_url": "https://[64:ff9b::127.0.0.1]:8443", "allow_private_networks": False},
        {"base_url": "https://mcp.example.com%2e"},
        {"base_url": "https://mcp.example.com\\evil"},
    ],
)
def test_oauth_proxy_config_validation_rejects_invalid_settings(config_kwargs: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {
        "upstream": _make_upstream(),
        "upstream_client_id": "upstream-client-1",
        "upstream_client_secret": "test-token-placeholder",
        "base_url": "https://mcp.example.com",
    }
    kwargs.update(config_kwargs)
    with pytest.raises(ValueError):
        OAuthProxyConfig(**kwargs)


@pytest.mark.parametrize(
    "loopback_base_url",
    [
        "http://127.0.0.1:8000/",
        "http://localhost:8000/",
        "http://[::1]:8000/",
    ],
)
def test_oauth_proxy_config_allows_http_loopback_base_url_without_allowing_private_networks(
    loopback_base_url: str,
) -> None:
    config = OAuthProxyConfig(
        upstream=oidc_provider(
            issuer="http://127.0.0.1:9000",
            authorization_endpoint="http://127.0.0.1:9000/authorize",
            token_endpoint="http://127.0.0.1:9000/token",
            allow_insecure_http=True,
        ),
        upstream_client_id="upstream-client-1",
        upstream_client_secret="test-token-placeholder",
        base_url=loopback_base_url,
        path_prefix="oauth/",
        allow_insecure_http=True,
        allow_private_networks=False,
        allow_loopback_redirects=False,
        allowed_redirect_hosts=("app.example.com",),
    )
    assert config.base_url == loopback_base_url.rstrip("/")
    assert config.path_prefix == "/oauth"
    assert config.allow_private_networks is False


@pytest.mark.anyio
@pytest.mark.parametrize("auth_method", ["client_secret_post", "client_secret_basic", "none"])
async def test_full_dcr_and_two_stage_pkce_s256_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    auth_method: TokenEndpointAuthMethod,
) -> None:
    _patch_dns(monkeypatch)
    seen_token_requests: list[tuple[dict[str, str], dict[str, str]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
        seen_token_requests.append((dict(request.headers), form))
        return httpx2.Response(
            200,
            json={
                "access_token": "test-token-placeholder",
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "test-token-placeholder-refresh",
            },
        )

    store = _RecordingStore()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        upstream = _make_upstream(
            auth_method=auth_method,
            extra_authorize_params={
                "access_type": "offline",
                "prompt": "consent",
                "client_id": "hijacked-client",
                "redirect_uri": "https://evil.example/cb",
                "state": "hijacked-state",
                "code_challenge": "hijacked-challenge",
                "code_challenge_method": "plain",
                "response_type": "token",
            },
        )
        service = _make_proxy(upstream=upstream, http_client=http_client, store=store)

        dcr_response = await service.register_client(
            {
                "client_name": "MCP Client",
                "redirect_uris": ["http://127.0.0.1:43210/callback?existing=1"],
                "grant_types": ["authorization_code", "refresh_token"],
            }
        )
        client_id = dcr_response["client_id"]
        assert client_id.startswith("mcp_")

        client_verifier, client_challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=client_id,
            redirect_uri="http://127.0.0.1:43210/callback?existing=1",
            response_type="code",
            code_challenge=client_challenge,
            code_challenge_method="S256",
            state="client-state-xyz",
            scope="openid email",
            resource="https://mcp.example.com/mcp",
        )

        upstream_query = {k: v[0] for k, v in parse_qs(urlsplit(upstream_url).query).items()}
        assert upstream_query["client_id"] == "upstream-client-1"
        assert upstream_query["redirect_uri"] == "https://mcp.example.com/oauth/callback"
        assert upstream_query["code_challenge_method"] == "S256"
        assert upstream_query["code_challenge"] != client_challenge
        assert upstream_query["state"] != "client-state-xyz"
        assert upstream_query["access_type"] == "offline"
        assert upstream_query["prompt"] == "consent"

        txn_id = upstream_query["state"]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-auth-code-1")
        assert len(seen_token_requests) == 1
        _assert_upstream_token_request(
            seen_token_requests[0][0],
            seen_token_requests[0][1],
            upstream_query["code_challenge"],
            auth_method,
        )
        assert seen_token_requests[0][1]["resource"] == "https://mcp.example.com/mcp"

        client_query = {k: v[0] for k, v in parse_qs(urlsplit(client_redirect).query).items()}
        assert client_query["existing"] == "1"
        assert client_query["state"] == "client-state-xyz"
        assert client_query["iss"] == "https://mcp.example.com"
        proxy_code = client_query["code"]

        with pytest.raises(OAuthProxyError) as replay_state_exc:
            await service.handle_callback(state=txn_id, code="upstream-auth-code-2")
        assert replay_state_exc.value.error == "invalid_request"

        tokens = await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": proxy_code,
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:43210/callback?existing=1",
                "code_verifier": client_verifier,
                "resource": "https://mcp.example.com/mcp",
            }
        )
        assert tokens["access_token"] == "test-token-placeholder"
        assert tokens["refresh_token"] != "test-token-placeholder-refresh"
        assert tokens["refresh_token"].startswith("mcp_rt_")

        with pytest.raises(OAuthProxyError) as replay_code_exc:
            await service.exchange_token(
                {
                    "grant_type": "authorization_code",
                    "code": proxy_code,
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:43210/callback?existing=1",
                    "code_verifier": client_verifier,
                }
            )
        assert replay_code_exc.value.error == "invalid_grant"

    expected_client_key = f"mcp-oauth:client:{hashlib.sha256(client_id.encode('utf-8')).hexdigest()}"
    expected_refresh_key = f"mcp-oauth:refresh:{hashlib.sha256(tokens['refresh_token'].encode('utf-8')).hexdigest()}"
    assert (expected_client_key, 86_400) in store.set_calls
    assert (f"mcp-oauth:txn:{txn_id}", 300) in store.set_calls
    assert (f"mcp-oauth:code:{proxy_code}", 300) in store.set_calls
    assert (expected_refresh_key, 86_400) in store.set_calls


@pytest.mark.anyio
async def test_failed_exchange_token_burns_single_use_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch)
    transport = httpx2.MockTransport(
        lambda _request: httpx2.Response(200, json={"access_token": "test-token-placeholder", "token_type": "Bearer"})
    )
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client)
        dcr = await service.register_client({"redirect_uris": ["http://localhost:8765/cb"]})
        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=dcr["client_id"],
            redirect_uri="http://localhost:8765/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-code")
        proxy_code = parse_qs(urlsplit(client_redirect).query)["code"][0]

        wrong_verifier, _ = generate_pkce_pair()
        with pytest.raises(OAuthProxyError) as bad_pkce:
            await service.exchange_token(
                {
                    "grant_type": "authorization_code",
                    "code": proxy_code,
                    "client_id": dcr["client_id"],
                    "redirect_uri": "http://localhost:8765/cb",
                    "code_verifier": wrong_verifier,
                }
            )
        assert bad_pkce.value.error == "invalid_grant"

        with pytest.raises(OAuthProxyError) as burned_code:
            await service.exchange_token(
                {
                    "grant_type": "authorization_code",
                    "code": proxy_code,
                    "client_id": dcr["client_id"],
                    "redirect_uri": "http://localhost:8765/cb",
                    "code_verifier": verifier,
                }
            )
        assert burned_code.value.error == "invalid_grant"


@pytest.mark.anyio
async def test_handle_callback_forwards_upstream_error_with_iss_and_query_params() -> None:
    service = _make_proxy()
    dcr = await service.register_client({"redirect_uris": ["http://127.0.0.1:9001/cb?foo=bar"]})
    _, challenge = generate_pkce_pair()
    upstream_url = await service.start_authorization(
        client_id=dcr["client_id"],
        redirect_uri="http://127.0.0.1:9001/cb?foo=bar",
        response_type="code",
        code_challenge=challenge,
        code_challenge_method="S256",
        state="client-state-1",
    )
    txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
    redirect_url = await service.handle_callback(
        state=txn_id,
        error="access_denied",
        error_description="User cancelled consent",
    )

    query = {k: v[0] for k, v in parse_qs(urlsplit(redirect_url).query).items()}
    assert query == {
        "foo": "bar",
        "error": "access_denied",
        "error_description": "User cancelled consent",
        "state": "client-state-1",
        "iss": "https://mcp.example.com",
    }


@pytest.mark.anyio
async def test_cimd_resolution_caches_client_and_runs_pkce_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch)
    cimd_url = "https://client.example.com/oauth/client-metadata.json"
    fetch_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal fetch_count
        if str(request.url) == cimd_url:
            fetch_count += 1
            return httpx2.Response(
                200,
                json={
                    "client_id": cimd_url,
                    "client_name": "Hosted Playground",
                    "redirect_uris": ["https://client.example.com/callback"],
                },
            )
        if str(request.url) == "https://idp.example.com/token":
            return httpx2.Response(200, json={"access_token": "test-token-placeholder", "token_type": "Bearer"})
        return httpx2.Response(404)

    store = MemoryStore()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        service = _make_proxy(
            http_client=http_client,
            store=store,
            allowed_redirect_hosts=("client.example.com",),
        )
        resolved = await service.resolve_client(cimd_url)
        assert isinstance(resolved, RegisteredClient)
        assert resolved.source == "cimd"
        assert resolved.client_id == cimd_url
        assert resolved.client_name == "Hosted Playground"
        assert resolved.redirect_uris == ("https://client.example.com/callback",)
        assert fetch_count == 1

        cached = await service.resolve_client(cimd_url)
        assert cached == resolved
        assert fetch_count == 1

        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=cimd_url,
            redirect_uri="https://client.example.com/callback",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-code")
        proxy_code = parse_qs(urlsplit(client_redirect).query)["code"][0]
        tokens = await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": proxy_code,
                "client_id": cimd_url,
                "redirect_uri": "https://client.example.com/callback",
                "code_verifier": verifier,
            }
        )
        assert tokens["access_token"] == "test-token-placeholder"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cimd_url", "resolved_ip"),
    [
        ("https://127.0.0.1/client.json", "93.184.216.34"),
        ("https://169.254.169.254/latest/meta-data", "93.184.216.34"),
        ("https://[::ffff:127.0.0.1]/client.json", "93.184.216.34"),
        ("https://[64:ff9b::127.0.0.1]/client.json", "93.184.216.34"),
        ("https://[64:ff9b:1::10.0.0.1]/client.json", "93.184.216.34"),
        ("https://rebind.example.com/client.json", "64:ff9b::127.0.0.1"),
        ("https://client.example.com%2e/client.json", "93.184.216.34"),
        ("https://client.example.com\\/client.json", "93.184.216.34"),
        ("https://rebind.example.com/client.json", "10.0.0.12"),
        ("https://client.example.com", "93.184.216.34"),
        ("https://client.example.com/", "93.184.216.34"),
        ("http://client.example.com/client.json", "93.184.216.34"),
    ],
)
async def test_cimd_rejects_ssrf_and_invalid_urls_before_network_call(
    monkeypatch: pytest.MonkeyPatch,
    cimd_url: str,
    resolved_ip: str,
) -> None:
    _patch_dns(monkeypatch, ip=resolved_ip)
    network_called = False

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal network_called
        network_called = True
        return httpx2.Response(200, json={})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        service = _make_proxy(http_client=http_client, allow_insecure_http=False, allow_private_networks=False)
        with pytest.raises(OAuthProxyError) as exc_info:
            await service.resolve_client(cimd_url)
        assert exc_info.value.error == "invalid_client"
        assert network_called is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("doc_payload", "status_code", "expected_error"),
    [
        (
            {"client_id": "https://other.example/c.json", "redirect_uris": ["http://127.0.0.1:8080/cb"]},
            200,
            "invalid_client",
        ),
        (
            {"client_id": "https://client.example.com/c.json", "redirect_uris": ["https://unallowlisted.example/cb"]},
            200,
            "invalid_redirect_uri",
        ),
        (
            {"client_id": "https://client.example.com/c.json", "redirect_uris": ["http://127.0.0.1:8080/cb"]},
            404,
            "invalid_client",
        ),
    ],
)
async def test_cimd_rejects_metadata_mismatch_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    doc_payload: dict[str, Any],
    status_code: int,
    expected_error: str,
) -> None:
    _patch_dns(monkeypatch)
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(status_code, json=doc_payload))
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client)
        with pytest.raises(OAuthProxyError) as exc_info:
            await service.resolve_client("https://client.example.com/c.json")
        assert exc_info.value.error == expected_error


@pytest.mark.anyio
async def test_cimd_aborts_oversized_streaming_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch)

    class _ChunkedStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"client_id":"https://client.example.com/c.json",'
            yield b'"padding":"' + (b"a" * 512) + b'"}'

    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, stream=_ChunkedStream()))
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client, max_cimd_bytes=128)
        with pytest.raises(OAuthProxyError) as exc_info:
            await service.resolve_client("https://client.example.com/c.json")
        assert exc_info.value.error == "invalid_client"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enable_dcr", "payload", "expected_error"),
    [
        (False, {"redirect_uris": ["http://127.0.0.1:8080/cb"]}, "access_denied"),
        (True, {"redirect_uris": ["https://untrusted.example/cb"]}, "invalid_redirect_uri"),
        (True, {"redirect_uris": []}, "invalid_redirect_uri"),
        (True, {"redirect_uris": ["http://127.0.0.1:8080/cb"], "grant_types": ["implicit"]}, "invalid_client_metadata"),
    ],
)
async def test_dcr_rejection_matrix(
    enable_dcr: bool,
    payload: dict[str, Any],
    expected_error: str,
) -> None:
    service = _make_proxy(enable_dcr=enable_dcr)
    with pytest.raises(OAuthProxyError) as exc_info:
        await service.register_client(payload)
    assert exc_info.value.error == expected_error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response_type", "redirect_uri", "code_challenge_method", "expected_error"),
    [
        ("code", "http://127.0.0.1:8080/cb", "plain", "invalid_request"),
        ("token", "http://127.0.0.1:8080/cb", "S256", "unsupported_response_type"),
        ("code", "http://127.0.0.1:9999/other", "S256", "invalid_redirect_uri"),
    ],
)
async def test_start_authorization_rejection_matrix(
    response_type: str,
    redirect_uri: str,
    code_challenge_method: str,
    expected_error: str,
) -> None:
    service = _make_proxy()
    dcr = await service.register_client({"redirect_uris": ["http://127.0.0.1:8080/cb"]})
    _, challenge = generate_pkce_pair()
    with pytest.raises(OAuthProxyError) as exc_info:
        await service.start_authorization(
            client_id=dcr["client_id"],
            redirect_uri=redirect_uri,
            response_type=response_type,
            code_challenge=challenge,
            code_challenge_method=code_challenge_method,
        )
    assert exc_info.value.error == expected_error


@pytest.mark.anyio
async def test_start_authorization_rejects_client_without_authorization_code_grant() -> None:
    service = _make_proxy()
    dcr = await service.register_client(
        {
            "redirect_uris": ["http://127.0.0.1:8080/cb"],
            "grant_types": ["refresh_token"],
        }
    )
    _, challenge = generate_pkce_pair()
    with pytest.raises(OAuthProxyError) as exc_info:
        await service.start_authorization(
            client_id=dcr["client_id"],
            redirect_uri="http://127.0.0.1:8080/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
    assert exc_info.value.error == "unauthorized_client"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("upstream_status", "upstream_json", "expected_error"),
    [
        (200, {"error": "bad_verification_code", "error_description": "Invalid code"}, "bad_verification_code"),
        (200, {"token_type": "Bearer"}, "server_error"),
        (400, {"error": "invalid_grant", "error_description": "Code expired"}, "invalid_grant"),
        (502, {"message": "bad gateway"}, "server_error"),
    ],
)
async def test_upstream_token_response_rejection_matrix(
    monkeypatch: pytest.MonkeyPatch,
    upstream_status: int,
    upstream_json: dict[str, Any],
    expected_error: str,
) -> None:
    _patch_dns(monkeypatch)
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(upstream_status, json=upstream_json))
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client)
        dcr = await service.register_client({"redirect_uris": ["http://127.0.0.1:8080/cb"]})
        _, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=dcr["client_id"],
            redirect_uri="http://127.0.0.1:8080/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        with pytest.raises(OAuthProxyError) as exc_info:
            await service.handle_callback(state=txn_id, code="upstream-code")
        assert exc_info.value.error == expected_error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("wrong_verifier", "invalid_grant"),
        ("mismatched_redirect_uri", "invalid_grant"),
        ("mismatched_client_id", "invalid_grant"),
        ("mismatched_resource", "invalid_target"),
        ("unsupported_grant_type", "unsupported_grant_type"),
    ],
)
async def test_exchange_token_rejection_matrix(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_error: str,
) -> None:
    _patch_dns(monkeypatch)
    transport = httpx2.MockTransport(
        lambda _request: httpx2.Response(200, json={"access_token": "test-token-placeholder", "token_type": "Bearer"})
    )
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client)
        dcr = await service.register_client({"redirect_uris": ["http://127.0.0.1:8080/cb"]})
        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=dcr["client_id"],
            redirect_uri="http://127.0.0.1:8080/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
            resource="https://mcp.example.com/mcp",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-code")
        proxy_code = parse_qs(urlsplit(client_redirect).query)["code"][0]

        wrong_verifier, _ = generate_pkce_pair()
        params: dict[str, str]
        if case == "unsupported_grant_type":
            params = {"grant_type": "client_credentials"}
        else:
            params = {
                "grant_type": "authorization_code",
                "code": proxy_code,
                "client_id": "other-client" if case == "mismatched_client_id" else dcr["client_id"],
                "redirect_uri": (
                    "http://127.0.0.1:8080/other" if case == "mismatched_redirect_uri" else "http://127.0.0.1:8080/cb"
                ),
                "code_verifier": wrong_verifier if case == "wrong_verifier" else verifier,
            }
            if case == "mismatched_resource":
                params["resource"] = "https://other.example.com/mcp"

        with pytest.raises(OAuthProxyError) as exc_info:
            await service.exchange_token(params)
        assert exc_info.value.error == expected_error


@pytest.mark.anyio
async def test_refresh_token_forwarding_and_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_dns(monkeypatch)
    seen_forms: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
        seen_forms.append(form)
        if form.get("grant_type") == "authorization_code":
            return httpx2.Response(
                200,
                json={
                    "access_token": "test-token-placeholder-initial",
                    "token_type": "Bearer",
                    "refresh_token": "upstream-refresh-1",
                },
            )
        if form.get("refresh_token") == "upstream-refresh-1":
            return httpx2.Response(
                200,
                json={
                    "access_token": "test-token-placeholder-rotated",
                    "token_type": "Bearer",
                    "refresh_token": "upstream-refresh-2",
                },
            )
        if form.get("refresh_token") == "upstream-refresh-2":
            return httpx2.Response(200, json={"error": "invalid_grant"})
        return httpx2.Response(200, json={"access_token": "test-token-placeholder-new", "token_type": "Bearer"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        service = _make_proxy(http_client=http_client)
        client_a = await service.register_client(
            {
                "redirect_uris": ["http://127.0.0.1:8080/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
            }
        )
        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=client_a["client_id"],
            redirect_uri="http://127.0.0.1:8080/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
            resource="https://mcp.example.com/mcp",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-code-1")
        proxy_code = parse_qs(urlsplit(client_redirect).query)["code"][0]

        initial_tokens = await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": proxy_code,
                "client_id": client_a["client_id"],
                "redirect_uri": "http://127.0.0.1:8080/cb",
                "code_verifier": verifier,
            }
        )
        proxy_refresh_1 = initial_tokens["refresh_token"]
        assert proxy_refresh_1 != "upstream-refresh-1"

        refreshed = await service.exchange_token(
            {
                "grant_type": "refresh_token",
                "client_id": client_a["client_id"],
                "refresh_token": proxy_refresh_1,
                "scope": "openid",
            }
        )
        assert refreshed["access_token"] == "test-token-placeholder-rotated"
        proxy_refresh_2 = refreshed["refresh_token"]
        assert proxy_refresh_2 != proxy_refresh_1
        assert proxy_refresh_2 != "upstream-refresh-2"
        assert seen_forms[1]["grant_type"] == "refresh_token"
        assert seen_forms[1]["refresh_token"] == "upstream-refresh-1"
        assert seen_forms[1]["scope"] == "openid"
        assert seen_forms[1]["resource"] == "https://mcp.example.com/mcp"
        assert seen_forms[1]["client_id"] == "upstream-client-1"
        assert seen_forms[1]["client_secret"] == "test-token-placeholder"

        with pytest.raises(OAuthProxyError) as old_rotated_exc:
            await service.exchange_token(
                {
                    "grant_type": "refresh_token",
                    "client_id": client_a["client_id"],
                    "refresh_token": proxy_refresh_1,
                }
            )
        assert old_rotated_exc.value.error == "invalid_grant"

        with pytest.raises(OAuthProxyError) as upstream_err_exc:
            await service.exchange_token(
                {
                    "grant_type": "refresh_token",
                    "client_id": client_a["client_id"],
                    "refresh_token": proxy_refresh_2,
                }
            )
        assert upstream_err_exc.value.error == "invalid_grant"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("missing_client_id", "invalid_client"),
        ("wrong_client_id", "invalid_grant"),
        ("unauthorized_grant", "unauthorized_client"),
        ("blank_refresh_token", "invalid_request"),
        ("unknown_refresh_token", "invalid_grant"),
        ("mismatched_resource", "invalid_target"),
    ],
)
async def test_refresh_token_client_binding_rejection_matrix(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_error: str,
) -> None:
    _patch_dns(monkeypatch)
    transport = httpx2.MockTransport(
        lambda _request: httpx2.Response(
            200,
            json={
                "access_token": "test-token-placeholder-initial",
                "token_type": "Bearer",
                "refresh_token": "upstream-refresh-1",
            },
        )
    )
    async with httpx2.AsyncClient(transport=transport) as http_client:
        service = _make_proxy(http_client=http_client)
        client_a = await service.register_client(
            {
                "redirect_uris": ["http://127.0.0.1:8080/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
            }
        )
        client_b = await service.register_client(
            {
                "redirect_uris": ["http://127.0.0.1:8081/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
            }
        )
        client_no_refresh = await service.register_client(
            {
                "redirect_uris": ["http://127.0.0.1:8082/cb"],
                "grant_types": ["authorization_code"],
            }
        )

        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=client_a["client_id"],
            redirect_uri="http://127.0.0.1:8080/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
            resource="https://mcp.example.com/mcp",
        )
        txn_id = parse_qs(urlsplit(upstream_url).query)["state"][0]
        client_redirect = await service.handle_callback(state=txn_id, code="upstream-code-1")
        proxy_code = parse_qs(urlsplit(client_redirect).query)["code"][0]
        tokens = await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": proxy_code,
                "client_id": client_a["client_id"],
                "redirect_uri": "http://127.0.0.1:8080/cb",
                "code_verifier": verifier,
            }
        )
        proxy_refresh = tokens["refresh_token"]

        params: dict[str, str] = {"grant_type": "refresh_token", "refresh_token": proxy_refresh}
        if case == "wrong_client_id":
            params["client_id"] = client_b["client_id"]
        elif case == "unauthorized_grant":
            params["client_id"] = client_no_refresh["client_id"]
        elif case == "blank_refresh_token":
            params["client_id"] = client_a["client_id"]
            params["refresh_token"] = "   "
        elif case == "unknown_refresh_token":
            params["client_id"] = client_a["client_id"]
            params["refresh_token"] = "mcp_rt_unknown"
        elif case == "mismatched_resource":
            params["client_id"] = client_a["client_id"]
            params["resource"] = "https://other.example.com/mcp"

        with pytest.raises(OAuthProxyError) as exc_info:
            await service.exchange_token(params)
        assert exc_info.value.error == expected_error


@pytest.mark.anyio
async def test_expired_pending_authorization_and_proxy_auth_code_are_rejected() -> None:
    store = MemoryStore()
    service = _make_proxy(store=store)

    expired_txn = PendingAuthorization(
        transaction_id="expired-txn",
        client_id="mcp_client",
        redirect_uri="http://127.0.0.1:8080/cb",
        client_code_challenge="challenge",
        upstream_code_verifier="verifier",
        expires_at=time.time() - 5.0,
    )
    await store.set("mcp-oauth:txn:expired-txn", encode_json(expired_txn), expires_in=60)

    with pytest.raises(OAuthProxyError) as txn_exc:
        await service.handle_callback(state="expired-txn", code="upstream-code")
    assert txn_exc.value.error == "invalid_request"
    assert await store.get("mcp-oauth:txn:expired-txn") is None

    verifier, challenge = generate_pkce_pair()
    expired_code = ProxyAuthCode(
        code="expired-code",
        client_id="mcp_client",
        redirect_uri="http://127.0.0.1:8080/cb",
        client_code_challenge=challenge,
        upstream_token_response={"access_token": "test-token-placeholder"},
        expires_at=time.time() - 5.0,
    )
    await store.set("mcp-oauth:code:expired-code", encode_json(expired_code), expires_in=60)

    with pytest.raises(OAuthProxyError) as code_exc:
        await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": "expired-code",
                "client_id": "mcp_client",
                "redirect_uri": "http://127.0.0.1:8080/cb",
                "code_verifier": verifier,
            }
        )
    assert code_exc.value.error == "invalid_grant"
    assert await store.get("mcp-oauth:code:expired-code") is None


@pytest.mark.anyio
async def test_proxied_opaque_token_authenticates_an_mcp_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """The opaque token that the proxy returns from the provider can call the MCP server."""
    _patch_dns(monkeypatch)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == "https://idp.example.com/token":
            return httpx2.Response(200, json={"access_token": "opaque-token", "token_type": "Bearer"})
        if request.content != b"access_token=opaque-token":
            return httpx2.Response(400, json={"error": "invalid_token"})
        expires = str(int(time.time()) + 3600)
        return httpx2.Response(200, json={"sub": "user-1", "aud": "upstream-client-1", "exp": expires})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        service = _make_proxy(http_client=http_client)
        client = await service.register_client({"redirect_uris": ["http://localhost:8765/cb"]})
        verifier, challenge = generate_pkce_pair()
        upstream_url = await service.start_authorization(
            client_id=client["client_id"],
            redirect_uri="http://localhost:8765/cb",
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        state = parse_qs(urlsplit(upstream_url).query)["state"][0]
        redirect = await service.handle_callback(state=state, code="upstream-code")
        tokens = await service.exchange_token(
            {
                "grant_type": "authorization_code",
                "code": parse_qs(urlsplit(redirect).query)["code"][0],
                "client_id": client["client_id"],
                "redirect_uri": "http://localhost:8765/cb",
                "code_verifier": verifier,
            }
        )

        oauth = OAuthAuthConfig(
            verifier=TokenInfoVerifier(audience="upstream-client-1", http_client=http_client),
            metadata=OAuthMetadataConfig(
                resource="https://mcp.example.com/mcp",
                authorization_servers=("https://mcp.example.com",),
            ),
        )
        app = Litestar(plugins=[LitestarMCP(MCPConfig(oauth=oauth))])
        body, headers = mcp_envelope("tools/list", {})
        async with AsyncTestClient(app=app) as mcp_client:
            accepted = await mcp_client.post(
                "/mcp", json=body, headers={**headers, "Authorization": f"Bearer {tokens['access_token']}"}
            )
            refused = await mcp_client.post(
                "/mcp", json=body, headers={**headers, "Authorization": "Bearer another-token"}
            )

    assert accepted.status_code == 200
    assert refused.status_code == 401

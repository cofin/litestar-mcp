"""Unit tests for RFC 9728 discovery routes, OAuth proxy router, MCPOAuthMiddleware, and mcp.auth exports."""

import importlib
import sys
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest
from litestar import Litestar, MediaType, Request, Response, Router, get, post
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers import BaseRouteHandler
from litestar.routes import HTTPRoute
from litestar.stores.memory import MemoryStore
from litestar.testing import TestClient

from litestar_mcp.mcp.auth.models import (
    OAuthAuthConfig,
    OAuthMetadataConfig,
    TokenVerificationError,
    VerifiedToken,
)
from litestar_mcp.mcp.auth.providers import UpstreamOAuthProviderConfig
from litestar_mcp.mcp.auth.proxy import OAuthProxyConfig, OAuthProxyService
from litestar_mcp.mcp.auth.routes import (
    MCPOAuthMiddleware,
    authenticate_mcp_http_request,
    build_oauth_proxy_router,
    build_protected_resource_metadata_router,
)
from litestar_mcp.mcp.auth.security import generate_pkce_pair
from litestar_mcp.mcp.auth.verifiers import StaticTokenVerifier

_VALID_TOKEN = "test-token-placeholder"
_EXPIRED_TOKEN = "test-expired-placeholder"
_READ_ONLY_TOKEN = "test-readonly-placeholder"
_NULL_SUB_CLAIM_TOKEN = "test-null-sub-placeholder"


class _StubVerifier:
    def __init__(self, *, error: TokenVerificationError | None = None) -> None:
        self._error = error

    async def verify_token(self, token: str) -> VerifiedToken | None:
        if self._error is not None:
            raise self._error
        if token == _VALID_TOKEN:
            return VerifiedToken(
                subject="alice",
                scopes=("mcp:read", "mcp:write"),
                claims={"sub": "alice", "email": "alice@example.com"},
            )
        if token == _READ_ONLY_TOKEN:
            return VerifiedToken(
                subject="bob",
                scopes=("mcp:read",),
                claims={"sub": "bob"},
            )
        if token == _NULL_SUB_CLAIM_TOKEN:
            return VerifiedToken(
                subject="svc",
                scopes=("mcp:read", "mcp:write"),
                claims={"sub": None, "username": "svc"},
            )
        return None


def _make_oauth_config(
    *,
    required_scopes: tuple[str, ...] = ("mcp:read",),
    advertise_root_metadata: bool = True,
    advertise_scoped_metadata: bool = True,
    realm: str | None = None,
    verifier: Any = None,
) -> OAuthAuthConfig:
    metadata = OAuthMetadataConfig(
        resource="https://mcp.example.com/mcp",
        authorization_servers=("https://idp.example.com",),
        scopes_supported=("mcp:read", "mcp:write"),
        required_scopes=required_scopes,
        resource_name="Litestar MCP",
    )
    return OAuthAuthConfig(
        verifier=verifier if verifier is not None else _StubVerifier(),
        metadata=metadata,
        realm=realm,
        advertise_root_metadata=advertise_root_metadata,
        advertise_scoped_metadata=advertise_scoped_metadata,
    )


def _make_proxy_service(
    *,
    enable_dcr: bool = True,
    base_url: str = "https://mcp.example.com",
    upstream_token_payload: dict[str, Any] | None = None,
) -> OAuthProxyService:
    payload = upstream_token_payload or {
        "access_token": _VALID_TOKEN,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": "test-refresh-placeholder",
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == "https://idp.example.com/token":
            return httpx2.Response(200, json=payload)
        return httpx2.Response(404, json={"error": "not_found"})

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    upstream = UpstreamOAuthProviderConfig(
        name="upstream",
        issuer="https://idp.example.com",
        authorization_endpoint="https://idp.example.com/authorize",
        token_endpoint="https://idp.example.com/token",
        scopes_supported=("openid", "profile"),
        token_endpoint_auth_method="client_secret_post",
    )
    config = OAuthProxyConfig(
        upstream=upstream,
        upstream_client_id="upstream-client",
        upstream_client_secret="test-upstream-secret-placeholder",
        base_url=base_url,
        path_prefix="/oauth",
        enable_dcr=enable_dcr,
        allow_private_networks=True,
        http_client=http_client,
    )
    return OAuthProxyService(config, store=MemoryStore())


@pytest.mark.parametrize(
    ("base_path", "expected_paths"),
    [
        (
            "/mcp",
            {
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
            },
        ),
        (
            "/",
            {"/.well-known/oauth-protected-resource"},
        ),
    ],
)
def test_protected_resource_metadata_router_mounts_expected_routes(
    base_path: str,
    expected_paths: set[str],
) -> None:
    oauth_config = _make_oauth_config()
    router = build_protected_resource_metadata_router(oauth_config, base_path=base_path)
    app = Litestar(route_handlers=[router])

    registered_get_paths = [
        route.path
        for route in app.routes
        if isinstance(route, HTTPRoute)
        for handler in route.route_handlers
        if route.path.startswith("/.well-known/") and "GET" in getattr(handler, "http_methods", ())
    ]
    assert set(registered_get_paths) == expected_paths
    assert len(registered_get_paths) == len(expected_paths)

    with TestClient(app=app) as client:
        for path in expected_paths:
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "public, max-age=300"
            body = resp.json()
            assert body["resource"] == "https://mcp.example.com/mcp"
            assert body["authorization_servers"] == ["https://idp.example.com"]
            assert body["scopes_supported"] == ["mcp:read", "mcp:write"]
            assert body["bearer_methods_supported"] == ["header"]
            assert body["resource_name"] == "Litestar MCP"


def test_protected_resource_metadata_router_respects_advertising_flags_and_handler_opts() -> None:
    oauth_config = _make_oauth_config(advertise_root_metadata=False, advertise_scoped_metadata=True)
    router = build_protected_resource_metadata_router(oauth_config, base_path="/api/mcp")
    app = Litestar(route_handlers=[router])

    for route in app.routes:
        if isinstance(route, HTTPRoute) and route.path.startswith("/.well-known/oauth-protected-resource"):
            for handler in route.route_handlers:
                if "GET" not in handler.http_methods:
                    continue
                assert handler.opt.get("exclude_from_auth") is True
                assert handler.include_in_schema is False

    with TestClient(app=app) as client:
        assert client.get("/.well-known/oauth-protected-resource").status_code == 404
        scoped = client.get("/.well-known/oauth-protected-resource/api/mcp")
        assert scoped.status_code == 200
        assert scoped.json()["resource"] == "https://mcp.example.com/mcp"


def test_oauth_proxy_router_full_authorization_code_flow() -> None:
    proxy_service = _make_proxy_service()
    router = build_oauth_proxy_router(proxy_service)
    app = Litestar(route_handlers=[router])

    verifier, challenge = generate_pkce_pair()
    with TestClient(app=app) as client:
        meta_resp = client.get("/.well-known/oauth-authorization-server")
        assert meta_resp.status_code == 200
        meta = meta_resp.json()
        assert meta["issuer"] == "https://mcp.example.com"
        assert meta["authorization_endpoint"] == "https://mcp.example.com/oauth/authorize"
        assert meta["token_endpoint"] == "https://mcp.example.com/oauth/token"
        assert meta["registration_endpoint"] == "https://mcp.example.com/oauth/register"
        assert meta["code_challenge_methods_supported"] == ["S256"]

        reg_resp = client.post(
            "/oauth/register",
            json={
                "redirect_uris": ["http://127.0.0.1:4321/callback"],
                "client_name": "MCP Test Client",
            },
        )
        assert reg_resp.status_code == 201
        assert reg_resp.headers.get("cache-control") == "no-store"
        client_id = reg_resp.json()["client_id"]

        auth_resp = client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:4321/callback",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "client-xyz",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        upstream_loc = urlsplit(auth_resp.headers["location"])
        assert (
            f"{upstream_loc.scheme}://{upstream_loc.netloc}{upstream_loc.path}" == "https://idp.example.com/authorize"
        )
        upstream_query = parse_qs(upstream_loc.query)
        txn_state = upstream_query["state"][0]
        assert upstream_query["code_challenge_method"] == ["S256"]

        callback_resp = client.get(
            "/oauth/callback",
            params={"state": txn_state, "code": "upstream-auth-code"},
            follow_redirects=False,
        )
        assert callback_resp.status_code == 302
        client_loc = urlsplit(callback_resp.headers["location"])
        assert f"{client_loc.scheme}://{client_loc.netloc}{client_loc.path}" == "http://127.0.0.1:4321/callback"
        client_query = parse_qs(client_loc.query)
        assert client_query["state"] == ["client-xyz"]
        assert client_query["iss"] == ["https://mcp.example.com"]
        proxy_code = client_query["code"][0]

        token_resp = client.post(
            "/oauth/token",
            content=urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": proxy_code,
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:4321/callback",
                    "code_verifier": verifier,
                }
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert token_resp.status_code == 200
        assert token_resp.headers.get("cache-control") == "no-store"
        assert token_resp.headers.get("pragma") == "no-cache"
        token_body = token_resp.json()
        assert token_body["access_token"] == _VALID_TOKEN
        assert token_body["token_type"] == "Bearer"
        assert token_body["refresh_token"] != "test-refresh-placeholder"
        assert token_body["refresh_token"].startswith("mcp_rt_")


@pytest.mark.anyio
async def test_oauth_proxy_router_json_token_exchange_and_dcr_disabled() -> None:
    from litestar_mcp.core.serialization import encode_json
    from litestar_mcp.mcp.auth.proxy import RegisteredClient, _ProxyRefreshToken

    proxy_service = _make_proxy_service(enable_dcr=False)
    client_id = "mcp_preexisting"
    bound_refresh = "mcp_rt_preexisting"
    await proxy_service.store.set(
        proxy_service._client_key(client_id),
        encode_json(
            RegisteredClient(
                client_id=client_id,
                redirect_uris=("http://127.0.0.1/cb",),
                grant_types=("authorization_code", "refresh_token"),
            )
        ),
        expires_in=3600,
    )
    await proxy_service.store.set(
        proxy_service._refresh_key(bound_refresh),
        encode_json(
            _ProxyRefreshToken(
                client_id=client_id,
                upstream_refresh_token="test-refresh-placeholder",
            )
        ),
        expires_in=3600,
    )

    router = build_oauth_proxy_router(proxy_service)
    app = Litestar(route_handlers=[router])

    with TestClient(app=app) as client:
        assert client.post("/oauth/register", json={"redirect_uris": ["http://127.0.0.1/cb"]}).status_code == 404
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert "registration_endpoint" not in meta

        unauth_refresh = client.post(
            "/oauth/token",
            json={"grant_type": "refresh_token", "refresh_token": bound_refresh},
        )
        assert unauth_refresh.status_code == 400
        assert unauth_refresh.json()["error"] == "invalid_client"

        refresh_resp = client.post(
            "/oauth/token",
            json={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": bound_refresh,
            },
        )
        assert refresh_resp.status_code == 200
        assert refresh_resp.headers.get("cache-control") == "no-store"
        assert refresh_resp.json()["access_token"] == _VALID_TOKEN
        assert refresh_resp.json()["refresh_token"] == bound_refresh


@pytest.mark.parametrize(
    ("base_url", "scoped_path", "expected_scoped_status"),
    [
        ("https://mcp.example.com/tenant/mcp", "/.well-known/oauth-authorization-server/tenant/mcp", 200),
        ("https://mcp.example.com", "/.well-known/oauth-authorization-server/tenant/mcp", 404),
    ],
)
def test_oauth_proxy_router_mounts_path_scoped_authorization_server_metadata(
    base_url: str,
    scoped_path: str,
    expected_scoped_status: int,
) -> None:
    proxy_service = _make_proxy_service(base_url=base_url)
    app = Litestar(route_handlers=[build_oauth_proxy_router(proxy_service)])

    with TestClient(app=app) as client:
        root_resp = client.get("/.well-known/oauth-authorization-server")
        assert root_resp.status_code == 200
        assert root_resp.headers.get("cache-control") == "public, max-age=300"

        scoped_resp = client.get(scoped_path)
        assert scoped_resp.status_code == expected_scoped_status
        if expected_scoped_status == 200:
            assert scoped_resp.headers.get("cache-control") == "public, max-age=300"
            assert scoped_resp.json() == root_resp.json()


@pytest.mark.parametrize(
    "missing_param",
    ["client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method"],
)
def test_oauth_proxy_router_authorize_missing_query_param_returns_400(missing_param: str) -> None:
    proxy_service = _make_proxy_service()
    app = Litestar(route_handlers=[build_oauth_proxy_router(proxy_service)])
    params = {
        "client_id": "mcp_123",
        "redirect_uri": "http://127.0.0.1:4321/callback",
        "response_type": "code",
        "code_challenge": "challenge-abc",
        "code_challenge_method": "S256",
    }
    params.pop(missing_param)

    with TestClient(app=app) as client:
        resp = client.get("/oauth/authorize", params=params)
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_request"


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "expected_error"),
    [
        ("GET", "/oauth/callback", {}, "invalid_request"),
        ("GET", "/oauth/callback", {"params": {"state": "unknown-state", "code": "abc"}}, "invalid_request"),
        (
            "POST",
            "/oauth/token",
            {"content": b"{not-json", "headers": {"Content-Type": "application/json"}},
            "invalid_request",
        ),
        ("POST", "/oauth/token", {"json": {}}, "invalid_request"),
        ("POST", "/oauth/token", {"json": {"grant_type": "client_credentials"}}, "unsupported_grant_type"),
        (
            "POST",
            "/oauth/token",
            {"content": b"grant_type=authorization_code", "headers": {"Content-Type": "text/plain"}},
            "invalid_request",
        ),
        (
            "POST",
            "/oauth/register",
            {"content": b"{bad-json", "headers": {"Content-Type": "application/json"}},
            "invalid_client_metadata",
        ),
    ],
)
def test_oauth_proxy_router_error_responses(
    method: str,
    path: str,
    kwargs: dict[str, Any],
    expected_error: str,
) -> None:
    proxy_service = _make_proxy_service()
    app = Litestar(route_handlers=[build_oauth_proxy_router(proxy_service)])

    with TestClient(app=app) as client:
        resp = client.request(method, path, **kwargs)
        assert resp.status_code == 400
        body = resp.json()
        assert body["error"] == expected_error
        assert "error_description" in body


@pytest.mark.parametrize(
    ("auth_header", "required_scopes", "advertise_scoped", "expected_status", "expected_error", "expected_www_parts"),
    [
        (
            None,
            ("mcp:read",),
            True,
            401,
            "unauthorized",
            ['resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'],
        ),
        (
            "Basic dXNlcjpwYXNz",
            ("mcp:read",),
            True,
            401,
            "unauthorized",
            ['resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'],
        ),
        (
            "Bearer   ",
            ("mcp:read",),
            True,
            401,
            "unauthorized",
            ['resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'],
        ),
        (
            f"bearer {_EXPIRED_TOKEN}",
            ("mcp:read",),
            True,
            401,
            "invalid_token",
            [
                'error="invalid_token"',
                'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"',
            ],
        ),
        (
            f"Bearer {_READ_ONLY_TOKEN}",
            ("mcp:read", "mcp:write"),
            True,
            403,
            "insufficient_scope",
            [
                'error="insufficient_scope"',
                'scope="mcp:read mcp:write"',
                'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"',
            ],
        ),
        (
            None,
            ("mcp:read",),
            False,
            401,
            "unauthorized",
            ['resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"'],
        ),
    ],
)
def test_authenticate_mcp_http_request_error_challenges(
    auth_header: str | None,
    required_scopes: tuple[str, ...],
    advertise_scoped: bool,
    expected_status: int,
    expected_error: str,
    expected_www_parts: list[str],
) -> None:
    oauth_config = _make_oauth_config(
        required_scopes=required_scopes,
        advertise_root_metadata=True,
        advertise_scoped_metadata=advertise_scoped,
        realm="mcp-realm",
    )

    @post("/mcp")
    async def endpoint(request: Request[Any, Any, Any]) -> Response[Any]:
        err = await authenticate_mcp_http_request(request, oauth_config, base_path="/mcp")
        if err is not None:
            return err
        return Response(content={"ok": True}, status_code=200, media_type=MediaType.JSON)

    app = Litestar(route_handlers=[endpoint])
    headers = {"Authorization": auth_header} if auth_header is not None else {}

    with TestClient(app=app) as client:
        resp = client.post("/mcp", headers=headers)
        assert resp.status_code == expected_status
        assert resp.headers.get("cache-control") == "no-store"
        www_auth = resp.headers.get("www-authenticate", "")
        assert www_auth.startswith('Bearer realm="mcp-realm"')
        for part in expected_www_parts:
            assert part in www_auth
        payload = resp.json()
        assert payload["error"] == expected_error
        assert "error_description" in payload
        assert "jsonrpc" not in payload


def test_authenticate_mcp_http_request_propagates_token_verification_error() -> None:
    err = TokenVerificationError(
        "Token lacks admin scope",
        error="insufficient_scope",
        status_code=403,
        required_scopes=("mcp:admin",),
    )
    oauth_config = _make_oauth_config(verifier=_StubVerifier(error=err), realm="custom")

    @post("/mcp")
    async def endpoint(request: Request[Any, Any, Any]) -> Response[Any]:
        auth_err = await authenticate_mcp_http_request(request, oauth_config, base_path="/mcp")
        if auth_err is not None:
            return auth_err
        return Response(content={"ok": True}, status_code=200, media_type=MediaType.JSON)

    app = Litestar(route_handlers=[endpoint])
    with TestClient(app=app) as client:
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {_VALID_TOKEN}"})
        assert resp.status_code == 403
        assert resp.headers.get("cache-control") == "no-store"
        www_auth = resp.headers.get("www-authenticate", "")
        assert 'realm="custom"' in www_auth
        assert 'error="insufficient_scope"' in www_auth
        assert 'scope="mcp:admin"' in www_auth
        assert resp.json() == {"error": "insufficient_scope", "error_description": "Token lacks admin scope"}


def test_authenticate_mcp_http_request_fails_closed_on_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import litestar_mcp.mcp.auth.routes as routes_mod

    secret_token = "test-secret-token-never-log"
    warning_messages: list[str] = []

    def capture_warning(msg: str, *args: Any, **_kwargs: Any) -> None:
        warning_messages.append(msg % args if args else msg)

    monkeypatch.setattr(routes_mod._logger, "warning", capture_warning)

    class _ValueErrorVerifier:
        async def verify_token(self, token: str) -> VerifiedToken | None:
            msg = f"DNS lookup failed for {token}"
            raise ValueError(msg)

    oauth_config = _make_oauth_config(verifier=_ValueErrorVerifier(), realm="mcp-realm")

    @post("/mcp")
    async def endpoint(request: Request[Any, Any, Any]) -> Response[Any]:
        auth_err = await authenticate_mcp_http_request(request, oauth_config, base_path="/mcp")
        if auth_err is not None:
            return auth_err
        return Response(content={"ok": True}, status_code=200, media_type=MediaType.JSON)

    app = Litestar(route_handlers=[endpoint])
    with TestClient(app=app) as client:
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {secret_token}"})

    assert resp.status_code == 401
    assert resp.headers.get("cache-control") == "no-store"
    www_auth = resp.headers.get("www-authenticate", "")
    assert 'error="invalid_token"' in www_auth
    assert 'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"' in www_auth
    assert resp.json()["error"] == "invalid_token"
    assert len(warning_messages) == 1
    assert secret_token not in warning_messages[0]


@pytest.mark.parametrize(
    ("token", "expected_sub", "expected_owner_id", "expected_username"),
    [
        (_VALID_TOKEN, "alice", "user:alice", None),
        (_NULL_SUB_CLAIM_TOKEN, "svc", "user:svc", "svc"),
    ],
)
def test_authenticate_mcp_http_request_populates_scope_identity(
    token: str,
    expected_sub: str,
    expected_owner_id: str,
    expected_username: str | None,
) -> None:
    oauth_config = _make_oauth_config(
        verifier=StaticTokenVerifier(
            {
                _VALID_TOKEN: VerifiedToken(
                    subject="alice",
                    scopes=("mcp:read", "mcp:write"),
                    claims={"sub": "alice"},
                ),
                _NULL_SUB_CLAIM_TOKEN: VerifiedToken(
                    subject="svc",
                    scopes=("mcp:read", "mcp:write"),
                    claims={"sub": None, "username": "svc"},
                ),
            }
        )
    )

    @post("/mcp")
    async def endpoint(request: Request[Any, Any, Any]) -> Response[Any]:
        auth_err = await authenticate_mcp_http_request(request, oauth_config, base_path="/mcp")
        if auth_err is not None:
            return auth_err
        auth_obj = request.scope["auth"]
        user_obj = request.scope["user"]
        return Response(
            content={
                "subject": auth_obj.subject,
                "user": user_obj,
                "owner_id": request.scope.get("state", {}).get("litestar_mcp.owner_id"),
            },
            status_code=200,
            media_type=MediaType.JSON,
        )

    app = Litestar(route_handlers=[endpoint])
    with TestClient(app=app) as client:
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["subject"] == expected_sub
        assert body["user"]["sub"] == expected_sub
        assert body["owner_id"] == expected_owner_id
        if expected_username is not None:
            assert body["user"]["username"] == expected_username


def test_authenticate_mcp_http_request_preserves_existing_scope_user() -> None:
    oauth_config = _make_oauth_config()
    existing_user = {"sub": "preexisting", "role": "admin"}

    @post("/mcp", status_code=200)
    async def endpoint(request: Request[Any, Any, Any]) -> dict[str, Any]:
        request.scope["user"] = existing_user
        auth_err = await authenticate_mcp_http_request(request, oauth_config, base_path="/mcp")
        assert auth_err is None
        return {
            "user": request.scope["user"],
            "owner_id": cast("dict[str, Any]", request.scope)["state"]["litestar_mcp.owner_id"],
            "subject": request.scope["auth"].subject,
        }

    app = Litestar(route_handlers=[endpoint])
    with TestClient(app=app) as client:
        resp = client.post("/mcp", headers={"Authorization": f"Bearer {_VALID_TOKEN}"})
        assert resp.status_code == 200
        assert resp.json() == {
            "user": existing_user,
            "owner_id": "user:alice",
            "subject": "alice",
        }


def test_mcp_oauth_middleware_runs_before_guards_and_stays_router_scoped() -> None:
    oauth_config = _make_oauth_config()
    guard_calls: list[tuple[str | None, str | None]] = []

    def require_auth_guard(connection: ASGIConnection[Any, Any, Any, Any], _: BaseRouteHandler) -> None:
        if connection.scope.get("method") == "OPTIONS":
            return
        subject = connection.auth.subject if connection.auth is not None else None
        user_sub = connection.user.get("sub") if isinstance(connection.user, dict) else None
        guard_calls.append((subject, user_sub))
        if subject is None or user_sub is None:
            raise NotAuthorizedException

    def validate_host_header(request: Request[Any, Any, Any]) -> Response[Any] | None:
        if request.headers.get("x-block-host") == "1":
            return Response(
                content={"error": "forbidden_host", "error_description": "Invalid Host"},
                status_code=403,
                media_type=MediaType.JSON,
            )
        return None

    @post("/", status_code=200)
    async def mcp_post(request: Request[Any, Any, Any]) -> dict[str, Any]:
        payload = await request.json()
        return {
            "payload": payload,
            "subject": request.scope["auth"].subject,
            "user_sub": request.scope["user"]["sub"],
            "owner_id": cast("dict[str, Any]", request.scope)["state"]["litestar_mcp.owner_id"],
        }

    @get("/public")
    async def public_route() -> dict[str, str]:
        return {"status": "public"}

    mcp_router = Router(
        path="/mcp",
        route_handlers=[mcp_post],
        guards=[require_auth_guard],
        middleware=[
            MCPOAuthMiddleware(
                oauth_config,
                base_path="/mcp",
                header_validator=validate_host_header,
            )
        ],
    )
    app = Litestar(route_handlers=[mcp_router, public_route])

    with TestClient(app=app) as client:
        blocked = client.post("/mcp", headers={"x-block-host": "1"}, json={"method": "tools/list"})
        assert blocked.status_code == 403
        assert blocked.json()["error"] == "forbidden_host"
        assert guard_calls == []

        unauth = client.post("/mcp", json={"method": "tools/list"})
        assert unauth.status_code == 401
        assert "WWW-Authenticate" in unauth.headers or "www-authenticate" in unauth.headers
        assert guard_calls == []

        opt_resp = client.options("/mcp")
        assert opt_resp.status_code == 204
        assert guard_calls == []

        pub_resp = client.get("/public")
        assert pub_resp.status_code == 200
        assert pub_resp.json() == {"status": "public"}

        ok_resp = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_VALID_TOKEN}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert ok_resp.status_code == 200
        assert guard_calls == [("alice", "alice")]
        body = ok_resp.json()
        assert body["subject"] == "alice"
        assert body["user_sub"] == "alice"
        assert body["owner_id"] == "user:alice"
        assert body["payload"] == {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def test_mcp_auth_package_lazy_exports_and_import_isolation() -> None:
    saved_modules = {
        name: sys.modules[name]
        for name in list(sys.modules.keys())
        if name == "litestar_mcp.mcp.auth" or name.startswith(("litestar_mcp.mcp.auth.", "jwt", "cryptography"))
    }
    for name in saved_modules:
        sys.modules.pop(name, None)

    try:
        auth_pkg = importlib.import_module("litestar_mcp.mcp.auth")
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert "litestar_mcp.mcp.auth.routes" not in sys.modules
        assert "litestar_mcp.mcp.auth.proxy" not in sys.modules
        assert "litestar_mcp.mcp.auth.providers" not in sys.modules
        assert "litestar_mcp.mcp.auth.verifiers" not in sys.modules

        models_mod = importlib.import_module("litestar_mcp.mcp.auth.models")
        assert hasattr(models_mod, "OAuthAuthConfig")
        assert "litestar_mcp.mcp.auth.routes" not in sys.modules
        assert "litestar_mcp.mcp.auth.proxy" not in sys.modules
        assert "litestar_mcp.mcp.auth.providers" not in sys.modules
        assert "litestar_mcp.mcp.auth.verifiers" not in sys.modules

        expected_exports = {
            "MCPOAuthMiddleware",
            "OAUTH_PROXY_STORE_NAME",
            "IntrospectionTokenVerifier",
            "JWTVerifier",
            "OAuthAuthConfig",
            "OAuthMetadataConfig",
            "OAuthProxyConfig",
            "OAuthProxyError",
            "OAuthProxyService",
            "PendingAuthorization",
            "ProtectedResourceMetadata",
            "ProxyAuthCode",
            "RegisteredClient",
            "StaticTokenVerifier",
            "TokenInfoVerifier",
            "TokenVerificationError",
            "TokenVerifier",
            "UpstreamOAuthProviderConfig",
            "VerifiedToken",
            "authenticate_mcp_http_request",
            "build_oauth_proxy_router",
            "build_protected_resource_metadata_router",
            "build_www_authenticate_header",
            "discover_oidc_provider",
            "generate_pkce_pair",
            "github_oauth_provider",
            "google_oauth_provider",
            "oidc_provider",
            "resolve_and_validate_url",
            "validate_outbound_url",
            "validate_redirect_uri",
            "verify_pkce_s256",
        }
        assert set(auth_pkg.__all__) == expected_exports
        assert expected_exports.issubset(set(dir(auth_pkg)))

        assert auth_pkg.MCPOAuthMiddleware is not None
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        missing_attr = "DoesNotExist"
        with pytest.raises(AttributeError, match=r"module 'litestar_mcp\.mcp\.auth' has no attribute 'DoesNotExist'"):
            getattr(auth_pkg, missing_attr)
    finally:
        for name in list(sys.modules.keys()):
            if name == "litestar_mcp.mcp.auth" or name.startswith("litestar_mcp.mcp.auth."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "symbol",
    [
        "MCPOAuthMiddleware",
        "OAUTH_PROXY_STORE_NAME",
        "IntrospectionTokenVerifier",
        "JWTVerifier",
        "OAuthAuthConfig",
        "OAuthMetadataConfig",
        "OAuthProxyConfig",
        "OAuthProxyError",
        "OAuthProxyService",
        "PendingAuthorization",
        "ProtectedResourceMetadata",
        "ProxyAuthCode",
        "RegisteredClient",
        "StaticTokenVerifier",
        "TokenInfoVerifier",
        "TokenVerificationError",
        "TokenVerifier",
        "UpstreamOAuthProviderConfig",
        "VerifiedToken",
        "authenticate_mcp_http_request",
        "build_oauth_proxy_router",
        "build_protected_resource_metadata_router",
        "build_www_authenticate_header",
        "discover_oidc_provider",
        "generate_pkce_pair",
        "github_oauth_provider",
        "google_oauth_provider",
        "oidc_provider",
        "resolve_and_validate_url",
        "validate_outbound_url",
        "validate_redirect_uri",
        "verify_pkce_s256",
    ],
)
def test_mcp_auth_all_exports_resolve(symbol: str) -> None:
    import litestar_mcp.mcp.auth as auth_pkg

    assert symbol in auth_pkg.__all__
    assert symbol in dir(auth_pkg)
    assert getattr(auth_pkg, symbol) is not None

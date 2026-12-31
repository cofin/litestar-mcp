"""Integration tests for OAuth 2.1 resource server, RFC 9728 metadata, guards, and proxy mounting."""

import json
import socket
import time
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from litestar import Litestar, Request, get
from litestar.connection import ASGIConnection
from litestar.di import NamedDependency
from litestar.exceptions import PermissionDeniedException
from litestar.handlers import BaseRouteHandler
from litestar.openapi.config import OpenAPIConfig
from litestar.params import FromQuery
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, MCPRequestContext
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.auth import (
    OAUTH_PROXY_STORE_NAME,
    JWTVerifier,
    OAuthAuthConfig,
    OAuthMetadataConfig,
    OAuthProxyConfig,
    StaticTokenVerifier,
    UpstreamOAuthProviderConfig,
    VerifiedToken,
    generate_pkce_pair,
)
from litestar_mcp.mcp.client import MCPStreamableHTTPClient
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION_HEADER, MCP_SESSION_ID_HEADER
from litestar_mcp.mcp.stdio import ASGIStreamingTransport

_ADMIN_TOKEN = "test-token-placeholder"
_USER_TOKEN = "test-user-token-placeholder"
_READ_ONLY_TOKEN = "test-readonly-token-placeholder"
_BOB_TOKEN = "test-bob-token-placeholder"
_INVALID_TOKEN = "test-invalid-token-placeholder"
_UPSTREAM_SECRET = "test-upstream-secret-placeholder"
_PROXY_ISSUED_TOKEN = "test-proxy-issued-token-placeholder"


def _make_static_oauth_config(
    *,
    required_scopes: tuple[str, ...] = ("mcp:read",),
    realm: str | None = None,
) -> OAuthAuthConfig:
    verifier = StaticTokenVerifier(
        {
            _ADMIN_TOKEN: VerifiedToken(
                subject="alice",
                client_id="cli-admin",
                scopes=("mcp:read", "mcp:write"),
                claims={"sub": "alice", "roles": ["admin"]},
            ),
            _USER_TOKEN: VerifiedToken(
                subject="carol",
                client_id="cli-user",
                scopes=("mcp:read", "mcp:write"),
                claims={"sub": "carol", "roles": ["user"]},
            ),
            _READ_ONLY_TOKEN: VerifiedToken(
                subject="dave",
                client_id="cli-readonly",
                scopes=("mcp:read",),
                claims={"sub": "dave", "roles": ["admin"]},
            ),
            _BOB_TOKEN: VerifiedToken(
                subject="bob",
                client_id="cli-bob",
                scopes=("mcp:read", "mcp:write"),
                claims={"sub": "bob", "roles": ["admin"]},
            ),
        }
    )
    metadata = OAuthMetadataConfig(
        resource="https://mcp.example.com/mcp",
        authorization_servers=("https://idp.example.com",),
        scopes_supported=("mcp:read", "mcp:write"),
        required_scopes=required_scopes,
        resource_name="Integration MCP Resource",
    )
    return OAuthAuthConfig(
        verifier=verifier,
        metadata=metadata,
        realm=realm,
    )


def _rpc_payload(method: str, params: dict[str, Any] | None = None, request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params if params is not None else {},
    }


def test_mcp_config_rejects_invalid_oauth_type() -> None:
    """Verify MCPConfig.__post_init__ rejects non-OAuthAuthConfig values."""
    with pytest.raises(TypeError, match="OAuthAuthConfig"):
        MCPConfig(oauth=cast("Any", "not-an-oauth-config"))


@pytest.mark.parametrize(
    ("method", "headers", "json_payload"),
    [
        ("POST", {}, _rpc_payload("tools/list")),
        (
            "GET",
            {"Accept": "text/event-stream", MCP_PROTOCOL_VERSION_HEADER: "2025-11-25"},
            None,
        ),
        ("DELETE", {MCP_PROTOCOL_VERSION_HEADER: "2025-11-25"}, None),
    ],
)
def test_oauth_resource_server_discovery_and_bearer_challenge(
    method: str,
    headers: dict[str, str],
    json_payload: dict[str, Any] | None,
) -> None:
    """Verify RFC 9728 discovery, route isolation, OPTIONS passthrough, and 401 Bearer challenges."""

    @get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @get("/ping", opt={"mcp_tool": "ping"})
    async def ping_tool() -> dict[str, str]:
        return {"pong": "ok"}

    plugin = LitestarMCP(MCPConfig(oauth=_make_static_oauth_config()))
    app = Litestar(
        plugins=[plugin],
        route_handlers=[health, ping_tool],
        openapi_config=OpenAPIConfig(title="OAuth Test API", version="1.0.0"),
    )

    with TestClient(app=app) as client:
        root_meta = client.get("/.well-known/oauth-protected-resource")
        assert root_meta.status_code == 200
        assert root_meta.json()["resource"] == "https://mcp.example.com/mcp"
        assert root_meta.json()["authorization_servers"] == ["https://idp.example.com"]

        scoped_meta = client.get("/.well-known/oauth-protected-resource/mcp")
        assert scoped_meta.status_code == 200
        assert scoped_meta.json() == root_meta.json()

        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok"}

        options_resp = client.options("/mcp")
        assert options_resp.status_code == 204

        if method == "POST":
            unauth = client.post("/mcp", headers=headers, json=json_payload)
        elif method == "GET":
            unauth = client.get("/mcp", headers=headers)
        else:
            unauth = client.delete("/mcp", headers=headers)

        assert unauth.status_code == 401
        assert unauth.headers.get("cache-control") == "no-store"
        www_auth = unauth.headers.get("www-authenticate", "")
        assert www_auth.startswith("Bearer ")
        assert 'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"' in www_auth
        body = unauth.json()
        assert "jsonrpc" not in body
        assert body["error"] == "unauthorized"

        invalid = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_INVALID_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert invalid.status_code == 401
        invalid_www = invalid.headers.get("www-authenticate", "")
        assert 'error="invalid_token"' in invalid_www
        assert 'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"' in invalid_www
        assert "jsonrpc" not in invalid.json()


def test_oauth_with_mcp_guards_enforces_401_before_guard_and_binds_principal() -> None:
    """Verify Host/Origin rejection and OAuth 401 precede MCPConfig.guards, and guards observe bound principal."""
    guard_observations: list[tuple[str | None, list[str]]] = []

    async def admin_guard(
        connection: ASGIConnection[Any, Any, Any, Any],
        _: BaseRouteHandler,
    ) -> None:
        user = connection.user
        auth = connection.auth
        subject = auth.subject if isinstance(auth, VerifiedToken) else None
        roles = list(user.get("roles", [])) if isinstance(user, dict) else []
        guard_observations.append((subject, roles))
        if not user or "admin" not in roles:
            msg = "Admin privileges required"
            raise PermissionDeniedException(msg)

    @get("/items", opt={"mcp_tool": "list_items"})
    async def list_items() -> list[dict[str, str]]:
        return [{"id": "1", "name": "widget"}]

    plugin = LitestarMCP(
        MCPConfig(
            oauth=_make_static_oauth_config(),
            guards=[admin_guard],
            allowed_hosts=["testserver.local"],
        )
    )
    app = Litestar(plugins=[plugin], route_handlers=[list_items])

    with TestClient(app=app) as client:
        options_resp = client.options("/mcp")
        assert options_resp.status_code == 204
        assert guard_observations == []

        bad_host = client.post(
            "/mcp",
            headers={"Host": "evil.example.com", "Authorization": f"Bearer {_ADMIN_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert bad_host.status_code == 403
        assert guard_observations == []

        bad_origin = client.post(
            "/mcp",
            headers={"Origin": "https://evil.example.com", "Authorization": f"Bearer {_ADMIN_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert bad_origin.status_code == 403
        assert guard_observations == []

        missing_auth = client.post("/mcp", json=_rpc_payload("tools/list"))
        assert missing_auth.status_code == 401
        assert "www-authenticate" in {k.lower() for k in missing_auth.headers}
        assert guard_observations == []

        forbidden_user = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_USER_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert forbidden_user.status_code == 403
        assert guard_observations == [("carol", ["user"])]

        ok_list = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert ok_list.status_code == 200
        assert "result" in ok_list.json()
        assert guard_observations == [("carol", ["user"]), ("alice", ["admin"])]

        ok_call = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            json=_rpc_payload("tools/call", {"name": "list_items", "arguments": {}}, request_id=2),
        )
        assert ok_call.status_code == 200
        assert decode_json(ok_call.json()["result"]["content"][0]["text"]) == [{"id": "1", "name": "widget"}]


@pytest.mark.anyio
async def test_oauth_scope_enforcement_and_tool_identity_propagation() -> None:
    """Verify 403 insufficient_scope, tools/call VerifiedToken propagation, and 2025-11-25 session isolation."""

    @get("/whoami", opt={"mcp_tool": "whoami"})
    async def whoami(
        request: Request[Any, Any, Any],
        mcp_context: NamedDependency[MCPRequestContext],
    ) -> dict[str, Any]:
        auth_obj = request.auth
        assert isinstance(auth_obj, VerifiedToken)
        return {
            "subject": auth_obj.subject,
            "scopes": list(auth_obj.scopes),
            "owner_id": mcp_context.owner_id,
        }

    plugin = LitestarMCP(
        MCPConfig(
            oauth=_make_static_oauth_config(required_scopes=("mcp:read", "mcp:write")),
        )
    )
    app = Litestar(plugins=[plugin], route_handlers=[whoami])

    with TestClient(app=app) as client:
        insufficient = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_READ_ONLY_TOKEN}"},
            json=_rpc_payload("tools/list"),
        )
        assert insufficient.status_code == 403
        assert insufficient.json()["error"] == "insufficient_scope"
        www_auth = insufficient.headers.get("www-authenticate", "")
        assert 'error="insufficient_scope"' in www_auth
        assert 'scope="mcp:read mcp:write"' in www_auth
        assert 'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"' in www_auth

        call_resp = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            json=_rpc_payload("tools/call", {"name": "whoami", "arguments": {}}, request_id=2),
        )
        assert call_resp.status_code == 200
        assert call_resp.json()["result"]["structuredContent"] == {
            "subject": "alice",
            "scopes": ["mcp:read", "mcp:write"],
            "owner_id": "user:alice",
        }

    async with app.lifespan():
        alice_client = MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            protocol_version="2025-11-25",
        )
        async with alice_client:
            init_result = await alice_client.initialize()
            assert init_result["protocolVersion"] == "2025-11-25"
            alice_session_id = alice_client.session_id
            assert isinstance(alice_session_id, str)
            assert alice_session_id

            tools = await alice_client.list_tools()
            assert [tool["name"] for tool in tools] == ["whoami"]

            identity = await alice_client.call_tool("whoami", {})
            assert identity == {
                "subject": "alice",
                "scopes": ["mcp:read", "mcp:write"],
                "owner_id": "user:alice",
            }

            async with httpx2.AsyncClient(transport=ASGIStreamingTransport(app)) as bob_http:
                bob_post = await bob_http.post(
                    "http://testserver.local/mcp",
                    headers={
                        "Authorization": f"Bearer {_BOB_TOKEN}",
                        MCP_PROTOCOL_VERSION_HEADER: "2025-11-25",
                        MCP_SESSION_ID_HEADER: alice_session_id,
                    },
                    json=_rpc_payload("tools/list", request_id=3),
                )
                assert bob_post.status_code == 404

                bob_delete = await bob_http.delete(
                    "http://testserver.local/mcp",
                    headers={
                        "Authorization": f"Bearer {_BOB_TOKEN}",
                        MCP_PROTOCOL_VERSION_HEADER: "2025-11-25",
                        MCP_SESSION_ID_HEADER: alice_session_id,
                    },
                )
                assert bob_delete.status_code == 404


@pytest.mark.anyio
async def test_oauth_jwt_verifier_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify RS256 JWTVerifier with mock JWKS protects /mcp across tools/list and tools/call."""
    jwt = pytest.importorskip("jwt")
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = "rsa-key-1"
    jwk_dict["use"] = "sig"
    jwks_payload = {"keys": [jwk_dict]}

    def jwks_handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == "https://idp.example.com/.well-known/jwks.json":
            return httpx2.Response(200, json=jwks_payload)
        return httpx2.Response(404, json={"error": "not_found"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(jwks_handler)) as jwks_http:
        verifier = JWTVerifier(
            issuer="https://idp.example.com",
            audience="https://mcp.example.com/mcp",
            jwks_uri="https://idp.example.com/.well-known/jwks.json",
            http_client=jwks_http,
        )
        oauth_config = OAuthAuthConfig(
            verifier=verifier,
            metadata=OAuthMetadataConfig(
                resource="https://mcp.example.com/mcp",
                authorization_servers=("https://idp.example.com",),
                scopes_supported=("mcp:read", "mcp:write"),
                required_scopes=("mcp:read",),
            ),
        )

        @get("/profile", opt={"mcp_tool": "profile"})
        async def profile(
            request: Request[Any, Any, Any],
            mcp_context: NamedDependency[MCPRequestContext],
        ) -> dict[str, Any]:
            auth_obj = request.auth
            assert isinstance(auth_obj, VerifiedToken)
            return {
                "subject": auth_obj.subject,
                "issuer": auth_obj.issuer,
                "owner_id": mcp_context.owner_id,
            }

        plugin = LitestarMCP(MCPConfig(oauth=oauth_config))
        app = Litestar(plugins=[plugin], route_handlers=[profile])

        token = jwt.encode(
            {
                "sub": "alice",
                "iss": "https://idp.example.com",
                "aud": "https://mcp.example.com/mcp",
                "exp": int(time.time()) + 300,
                "scope": "mcp:read mcp:write",
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "rsa-key-1"},
        )

        async with (
            app.lifespan(),
            MCPStreamableHTTPClient(
                "http://testserver.local/mcp",
                transport=ASGIStreamingTransport(app),
                headers={"Authorization": f"Bearer {token}"},
                protocol_version="2026-07-28",
            ) as client,
        ):
            await client.initialize()
            tools = await client.list_tools()
            assert [tool["name"] for tool in tools] == ["profile"]

            result = await client.call_tool("profile", {})
            assert result == {
                "subject": "alice",
                "issuer": "https://idp.example.com",
                "owner_id": "user:alice",
            }


def test_oauth_proxy_mounted_by_plugin_end_to_end() -> None:
    """Verify OAuthProxy routes mounted by LitestarMCP issue tokens accepted by /mcp."""

    async def upstream_handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == "https://idp.example.com/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": _PROXY_ISSUED_TOKEN,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": "upstream-refresh-placeholder",
                    "scope": "mcp:read mcp:write",
                },
            )
        return httpx2.Response(404, json={"error": "not_found"})

    upstream_http = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream_handler))
    upstream = UpstreamOAuthProviderConfig(
        name="upstream",
        issuer="https://idp.example.com",
        authorization_endpoint="https://idp.example.com/authorize",
        token_endpoint="https://idp.example.com/token",
        scopes_supported=("mcp:read", "mcp:write"),
        token_endpoint_auth_method="client_secret_post",
    )
    proxy_config = OAuthProxyConfig(
        upstream=upstream,
        upstream_client_id="upstream-client",
        upstream_client_secret=_UPSTREAM_SECRET,
        base_url="https://mcp.example.com",
        path_prefix="/oauth",
        enable_dcr=True,
        allow_private_networks=True,
        http_client=upstream_http,
    )
    oauth_config = OAuthAuthConfig(
        verifier=StaticTokenVerifier(
            {
                _PROXY_ISSUED_TOKEN: VerifiedToken(
                    subject="proxy-user",
                    scopes=("mcp:read", "mcp:write"),
                    claims={"sub": "proxy-user"},
                )
            }
        ),
        metadata=OAuthMetadataConfig(
            resource="https://mcp.example.com/mcp",
            authorization_servers=("https://mcp.example.com",),
            scopes_supported=("mcp:read", "mcp:write"),
            required_scopes=("mcp:read",),
        ),
        proxy=proxy_config,
    )

    @get("/echo", opt={"mcp_tool": "echo"})
    async def echo(
        request: Request[Any, Any, Any],
        mcp_context: NamedDependency[MCPRequestContext],
        message: FromQuery[str] = "hello",
    ) -> dict[str, Any]:
        return {
            "message": message,
            "owner_id": mcp_context.owner_id,
            "subject": request.auth.subject,
        }

    plugin = LitestarMCP(MCPConfig(oauth=oauth_config))
    app = Litestar(plugins=[plugin], route_handlers=[echo])

    code_verifier, code_challenge = generate_pkce_pair()
    redirect_uri = "http://127.0.0.1:4321/callback"

    with TestClient(app=app) as client:
        assert app.stores.get(OAUTH_PROXY_STORE_NAME) is not None

        as_meta = client.get("/.well-known/oauth-authorization-server")
        assert as_meta.status_code == 200
        meta_json = as_meta.json()
        assert meta_json["issuer"] == "https://mcp.example.com"
        assert meta_json["registration_endpoint"] == "https://mcp.example.com/oauth/register"

        reg = client.post(
            "/oauth/register",
            json={
                "redirect_uris": [redirect_uri],
                "client_name": "Proxy Integration Client",
                "grant_types": ["authorization_code", "refresh_token"],
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        auth = client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": "client-state-1",
                "scope": "mcp:read mcp:write",
                "resource": "https://mcp.example.com/mcp",
            },
            follow_redirects=False,
        )
        assert auth.status_code == 302
        upstream_query = parse_qs(urlsplit(auth.headers["location"]).query)
        txn_state = upstream_query["state"][0]

        cb = client.get(
            "/oauth/callback",
            params={"state": txn_state, "code": "upstream-code-123"},
            follow_redirects=False,
        )
        assert cb.status_code == 302
        client_query = parse_qs(urlsplit(cb.headers["location"]).query)
        assert client_query["state"] == ["client-state-1"]
        proxy_code = client_query["code"][0]

        tok = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code": proxy_code,
                "code_verifier": code_verifier,
                "resource": "https://mcp.example.com/mcp",
            },
        )
        assert tok.status_code == 200
        tok_body = tok.json()
        access_token = tok_body["access_token"]
        proxy_refresh_token = tok_body["refresh_token"]
        assert access_token == _PROXY_ISSUED_TOKEN
        assert proxy_refresh_token != "upstream-refresh-placeholder"
        assert proxy_refresh_token.startswith("mcp_rt_")

        good_refresh = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": proxy_refresh_token,
            },
        )
        assert good_refresh.status_code == 200
        assert good_refresh.json()["access_token"] == _PROXY_ISSUED_TOKEN

        list_resp = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access_token}"},
            json=_rpc_payload("tools/list"),
        )
        assert list_resp.status_code == 200
        assert [t["name"] for t in list_resp.json()["result"]["tools"]] == ["echo"]

        call_resp = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access_token}"},
            json=_rpc_payload("tools/call", {"name": "echo", "arguments": {"message": "hi"}}, request_id=2),
        )
        assert call_resp.status_code == 200
        assert call_resp.json()["result"]["structuredContent"] == {
            "message": "hi",
            "owner_id": "user:proxy-user",
            "subject": "proxy-user",
        }


def test_oauth_disabled_preserves_unauthenticated_and_omits_discovery_routes() -> None:
    """Verify MCPConfig(oauth=None) leaves unauthenticated MCP routes unchanged and mounts no OAuth routes."""

    @get("/ping", opt={"mcp_tool": "ping"})
    async def ping_tool() -> dict[str, str]:
        return {"pong": "ok"}

    app = Litestar(plugins=[LitestarMCP(MCPConfig())], route_handlers=[ping_tool])
    with TestClient(app=app) as client:
        assert client.get("/.well-known/oauth-protected-resource").status_code == 404
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404
        resp = client.post("/mcp", json=_rpc_payload("tools/list"))
        assert resp.status_code == 200
        assert [t["name"] for t in resp.json()["result"]["tools"]] == ["ping"]

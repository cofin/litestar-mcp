"""Unit tests for upstream OAuth 2.1 / OIDC provider configs and async OIDC discovery."""

import dataclasses
import socket
import subprocess
import sys
from typing import Any, cast

import httpx2
import pytest

from litestar_mcp.core.serialization import encode_json
from litestar_mcp.mcp.auth.providers import (
    UpstreamOAuthProviderConfig,
    discover_oidc_provider,
    github_oauth_provider,
    google_oauth_provider,
    oidc_provider,
)


def _patch_public_dns(monkeypatch: pytest.MonkeyPatch, ip: str = "93.184.216.34") -> None:
    def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def test_providers_module_does_not_eagerly_import_jwt() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, litestar_mcp.mcp.auth.providers; "
                "assert 'jwt' not in sys.modules and 'cryptography' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_google_oauth_provider_defaults_and_overrides() -> None:
    default_provider = google_oauth_provider()
    assert default_provider.name == "google"
    assert default_provider.issuer == "https://accounts.google.com"
    assert default_provider.authorization_endpoint == "https://accounts.google.com/o/oauth2/v2/auth"
    assert default_provider.token_endpoint == "https://oauth2.googleapis.com/token"
    assert default_provider.jwks_uri == "https://www.googleapis.com/oauth2/v3/certs"
    assert default_provider.revocation_endpoint == "https://oauth2.googleapis.com/revoke"
    assert default_provider.introspection_endpoint is None
    assert default_provider.scopes_supported == ("openid", "email", "profile")
    assert default_provider.token_endpoint_auth_method == "client_secret_post"
    assert default_provider.extra_authorize_params == {"access_type": "offline", "prompt": "consent"}
    assert default_provider.allow_insecure_http is False

    custom_provider = google_oauth_provider(
        scopes=["openid", "email", "openid"],
        access_type="online",
        prompt=None,
    )
    assert custom_provider.scopes_supported == ("openid", "email")
    assert custom_provider.extra_authorize_params == {"access_type": "online"}


def test_github_oauth_provider_defaults_and_overrides() -> None:
    default_provider = github_oauth_provider()
    assert default_provider.name == "github"
    assert default_provider.issuer == "https://github.com"
    assert default_provider.authorization_endpoint == "https://github.com/login/oauth/authorize"
    assert default_provider.token_endpoint == "https://github.com/login/oauth/access_token"
    assert default_provider.jwks_uri is None
    assert default_provider.revocation_endpoint is None
    assert default_provider.introspection_endpoint is None
    assert default_provider.scopes_supported == ("read:user", "user:email")
    assert default_provider.token_endpoint_auth_method == "client_secret_post"
    assert default_provider.extra_authorize_params == {}
    assert default_provider.allow_insecure_http is False

    custom_provider = github_oauth_provider(scopes=["repo", "user:email", "repo"])
    assert custom_provider.scopes_supported == ("repo", "user:email")


def test_oidc_provider_defaults_and_optional_endpoints() -> None:
    provider = oidc_provider(
        issuer="https://idp.example.com",
        authorization_endpoint="https://idp.example.com/authorize",
        token_endpoint="https://idp.example.com/token",
        jwks_uri="https://idp.example.com/.well-known/jwks.json",
        revocation_endpoint="https://idp.example.com/revoke",
        introspection_endpoint="https://idp.example.com/introspect",
    )
    assert provider.name == "oidc"
    assert provider.issuer == "https://idp.example.com"
    assert provider.authorization_endpoint == "https://idp.example.com/authorize"
    assert provider.token_endpoint == "https://idp.example.com/token"
    assert provider.jwks_uri == "https://idp.example.com/.well-known/jwks.json"
    assert provider.revocation_endpoint == "https://idp.example.com/revoke"
    assert provider.introspection_endpoint == "https://idp.example.com/introspect"
    assert provider.scopes_supported == ("openid", "profile", "email")
    assert provider.token_endpoint_auth_method == "client_secret_basic"
    assert provider.extra_authorize_params == {}
    assert provider.allow_insecure_http is False
    assert provider.allow_private_networks is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "http://idp.example.com"},
        {"authorization_endpoint": "http://idp.example.com/authorize"},
        {"token_endpoint": "http://idp.example.com/token"},
        {"jwks_uri": "http://idp.example.com/jwks.json"},
        {"revocation_endpoint": "http://idp.example.com/revoke"},
        {"introspection_endpoint": "http://idp.example.com/introspect"},
        {"issuer": "https://127.0.0.1:8443"},
        {"token_endpoint": "https://169.254.169.254/token"},
        {"jwks_uri": "https://localhost/jwks.json"},
        {"name": "   "},
        {"token_endpoint_auth_method": "private_key_jwt"},
        {"issuer": "https://[64:ff9b::127.0.0.1]"},
        {"token_endpoint": "https://[64:ff9b:1::10.0.0.1]/token"},
        {"issuer": "https://idp.example.com%2e/"},
        {"token_endpoint": "https://idp.example.com\\/token"},
        {"issuer": "http://169.254.169.254", "allow_insecure_http": True},
        {"token_endpoint": "http://10.0.0.1/token", "allow_insecure_http": True},
        {"jwks_uri": "http://192.168.1.1/jwks", "allow_insecure_http": True},
    ],
)
def test_oidc_provider_rejects_unsafe_or_invalid_defaults(overrides: dict[str, Any]) -> None:
    base_kwargs: dict[str, Any] = {
        "issuer": "https://idp.example.com",
        "authorization_endpoint": "https://idp.example.com/authorize",
        "token_endpoint": "https://idp.example.com/token",
    }
    base_kwargs.update(overrides)
    with pytest.raises(ValueError):
        oidc_provider(**base_kwargs)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://[::1]:8080",
        "http://idp.local.example",
    ],
)
def test_oidc_provider_accepts_insecure_http_when_enabled(base_url: str) -> None:
    provider = oidc_provider(
        issuer=base_url,
        authorization_endpoint=f"{base_url}/authorize",
        token_endpoint=f"{base_url}/token",
        jwks_uri=f"{base_url}/jwks.json",
        revocation_endpoint=f"{base_url}/revoke",
        introspection_endpoint=f"{base_url}/introspect",
        allow_insecure_http=True,
    )
    assert provider.issuer == base_url
    assert provider.authorization_endpoint == f"{base_url}/authorize"
    assert provider.token_endpoint == f"{base_url}/token"
    assert provider.allow_insecure_http is True
    assert provider.allow_private_networks is False


def test_oidc_provider_accepts_private_networks_only_when_explicitly_enabled() -> None:
    provider = oidc_provider(
        issuer="http://169.254.169.254:8080",
        authorization_endpoint="http://10.0.0.1:8080/authorize",
        token_endpoint="https://[64:ff9b::127.0.0.1]/token",
        allow_insecure_http=True,
        allow_private_networks=True,
    )
    assert provider.allow_private_networks is True
    assert provider.issuer == "http://169.254.169.254:8080"


def test_upstream_provider_config_is_frozen_and_defensively_copies_extra_params() -> None:
    params = {"audience": "https://api.example.com/mcp"}
    provider = UpstreamOAuthProviderConfig(
        name="auth0",
        issuer="https://tenant.example.com",
        authorization_endpoint="https://tenant.example.com/authorize",
        token_endpoint="https://tenant.example.com/oauth/token",
        extra_authorize_params=params,
    )
    params["audience"] = "mutated"
    assert provider.extra_authorize_params == {"audience": "https://api.example.com/mcp"}

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", provider).name = "other"

    with pytest.raises(TypeError, match="scopes_supported"):
        UpstreamOAuthProviderConfig(
            name="bad-scopes",
            issuer="https://tenant.example.com",
            authorization_endpoint="https://tenant.example.com/authorize",
            token_endpoint="https://tenant.example.com/oauth/token",
            scopes_supported=cast("Any", "openid"),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "issuer",
        "expected_url",
        "doc_issuer",
        "auth_methods",
        "expected_auth_method",
        "explicit_scopes",
        "expected_scopes",
    ),
    [
        (
            "https://idp.example.com",
            "https://idp.example.com/.well-known/openid-configuration",
            "https://idp.example.com",
            ["client_secret_basic", "client_secret_post"],
            "client_secret_basic",
            None,
            ("openid", "email", "profile", "offline_access"),
        ),
        (
            "https://idp.example.com/",
            "https://idp.example.com/.well-known/openid-configuration",
            "https://idp.example.com",
            ["client_secret_post"],
            "client_secret_post",
            ("openid", "mcp:read"),
            ("openid", "mcp:read"),
        ),
        (
            "https://idp.example.com/realms/demo",
            "https://idp.example.com/realms/demo/.well-known/openid-configuration",
            "https://idp.example.com/realms/demo/",
            None,
            "client_secret_basic",
            None,
            ("openid", "profile", "email"),
        ),
        (
            "https://idp.example.com/public",
            "https://idp.example.com/public/.well-known/openid-configuration",
            "https://idp.example.com/public",
            ["none"],
            "none",
            None,
            ("openid", "profile", "email"),
        ),
    ],
)
async def test_discover_oidc_provider_parses_valid_configuration(
    monkeypatch: pytest.MonkeyPatch,
    issuer: str,
    expected_url: str,
    doc_issuer: str,
    auth_methods: list[str] | None,
    expected_auth_method: str,
    explicit_scopes: tuple[str, ...] | None,
    expected_scopes: tuple[str, ...],
) -> None:
    _patch_public_dns(monkeypatch)
    seen_requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(request)
        doc: dict[str, Any] = {
            "issuer": doc_issuer,
            "authorization_endpoint": "https://idp.example.com/oauth2/authorize",
            "token_endpoint": "https://idp.example.com/oauth2/token",
            "jwks_uri": "https://idp.example.com/oauth2/jwks",
            "revocation_endpoint": "https://idp.example.com/oauth2/revoke",
            "introspection_endpoint": "https://idp.example.com/oauth2/introspect",
        }
        if auth_methods is not None:
            doc["token_endpoint_auth_methods_supported"] = auth_methods
        if explicit_scopes is None and doc_issuer == "https://idp.example.com":
            doc["scopes_supported"] = ["openid", "email", "profile", "offline_access"]
        return httpx2.Response(200, content=encode_json(doc), headers={"content-type": "application/json"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        config = await discover_oidc_provider(
            issuer,
            name="custom-oidc",
            scopes=explicit_scopes,
            http_client=client,
        )

    assert len(seen_requests) == 1
    assert seen_requests[0].method == "GET"
    assert str(seen_requests[0].url) == expected_url
    assert seen_requests[0].headers.get("accept") == "application/json"
    assert config.name == "custom-oidc"
    assert config.issuer == doc_issuer
    assert config.authorization_endpoint == "https://idp.example.com/oauth2/authorize"
    assert config.token_endpoint == "https://idp.example.com/oauth2/token"
    assert config.jwks_uri == "https://idp.example.com/oauth2/jwks"
    assert config.revocation_endpoint == "https://idp.example.com/oauth2/revoke"
    assert config.introspection_endpoint == "https://idp.example.com/oauth2/introspect"
    assert config.token_endpoint_auth_method == expected_auth_method
    assert config.scopes_supported == expected_scopes
    assert config.allow_insecure_http is False


@pytest.mark.anyio
async def test_discover_oidc_provider_disables_redirects_even_with_caller_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)
    request_count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal request_count
        request_count += 1
        return httpx2.Response(
            302,
            headers={"location": "https://evil.example.com/.well-known/openid-configuration"},
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(ValueError, match="HTTP status 302"):
            await discover_oidc_provider("https://idp.example.com", http_client=client)

    assert request_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("issuer", "resolved_ip", "status_code", "body", "expect_network_call", "error_pattern"),
    [
        (
            "https://idp.example.com",
            "93.184.216.34",
            404,
            b'{"error": "not_found"}',
            True,
            "HTTP status 404",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            500,
            b"internal error",
            True,
            "HTTP status 500",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            b"not-json",
            True,
            "valid JSON",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            b"[]",
            True,
            "JSON object",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            encode_json(
                {
                    "issuer": "https://other.example.com",
                    "authorization_endpoint": "https://idp.example.com/auth",
                    "token_endpoint": "https://idp.example.com/token",
                }
            ),
            True,
            "issuer mismatch",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            encode_json(
                {
                    "issuer": "https://idp.example.com",
                    "token_endpoint": "https://idp.example.com/token",
                }
            ),
            True,
            "authorization_endpoint",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            encode_json(
                {
                    "issuer": "https://idp.example.com",
                    "authorization_endpoint": "https://idp.example.com/auth",
                }
            ),
            True,
            "token_endpoint",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            encode_json(
                {
                    "issuer": "https://idp.example.com",
                    "authorization_endpoint": "http://idp.example.com/auth",
                    "token_endpoint": "https://idp.example.com/token",
                }
            ),
            True,
            "https scheme",
        ),
        (
            "https://idp.example.com",
            "93.184.216.34",
            200,
            encode_json(
                {
                    "issuer": "https://idp.example.com",
                    "authorization_endpoint": "https://idp.example.com/auth",
                    "token_endpoint": "https://169.254.169.254/token",
                }
            ),
            True,
            "disallowed IP",
        ),
        (
            "https://169.254.169.254",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "disallowed IP",
        ),
        (
            "https://127.0.0.1",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "disallowed IP",
        ),
        (
            "https://localhost",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "loopback",
        ),
        (
            "http://idp.example.com",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "https scheme",
        ),
        (
            "https://idp.example.com?foo=bar",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "query",
        ),
        (
            "https://rebind.example.com",
            "10.0.0.1",
            200,
            b"{}",
            False,
            "disallowed IP",
        ),
        (
            "https://rebind.example.com",
            "64:ff9b::127.0.0.1",
            200,
            b"{}",
            False,
            "disallowed IP",
        ),
        (
            "https://rebind.example.com",
            "64:ff9b:1::10.0.0.1",
            200,
            b"{}",
            False,
            "disallowed IP",
        ),
        (
            "https://idp.example.com%2e",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "netloc",
        ),
        (
            "https://idp.example.com\\evil",
            "93.184.216.34",
            200,
            b"{}",
            False,
            "netloc",
        ),
    ],
)
async def test_discover_oidc_provider_failure_cases(
    monkeypatch: pytest.MonkeyPatch,
    issuer: str,
    resolved_ip: str,
    status_code: int,
    body: bytes,
    expect_network_call: bool,
    error_pattern: str,
) -> None:
    _patch_public_dns(monkeypatch, ip=resolved_ip)
    calls = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(status_code, content=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match=error_pattern):
            await discover_oidc_provider(issuer, http_client=client)

    assert (calls > 0) is expect_network_call


@pytest.mark.anyio
async def test_discover_oidc_provider_local_dev_and_private_network_controls() -> None:
    calls = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        doc = {
            "issuer": "http://127.0.0.1:8080",
            "authorization_endpoint": "http://127.0.0.1:8080/authorize",
            "token_endpoint": "http://127.0.0.1:8080/token",
        }
        return httpx2.Response(200, content=encode_json(doc))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="disallowed IP"):
            await discover_oidc_provider(
                "http://127.0.0.1:8080",
                allow_insecure_http=True,
                allow_private_networks=False,
                http_client=client,
            )
        assert calls == 0

        config = await discover_oidc_provider(
            "http://127.0.0.1:8080",
            allow_insecure_http=True,
            allow_private_networks=True,
            http_client=client,
        )

    assert calls == 1
    assert config.issuer == "http://127.0.0.1:8080"
    assert config.authorization_endpoint == "http://127.0.0.1:8080/authorize"
    assert config.token_endpoint == "http://127.0.0.1:8080/token"
    assert config.allow_insecure_http is True
    assert config.allow_private_networks is True


@pytest.mark.anyio
async def test_discover_oidc_provider_manages_owned_async_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)
    seen_client_kwargs: list[dict[str, Any]] = []
    real_async_client = httpx2.AsyncClient

    def handler(_request: httpx2.Request) -> httpx2.Response:
        doc = {
            "issuer": "https://idp.example.com",
            "authorization_endpoint": "https://idp.example.com/authorize",
            "token_endpoint": "https://idp.example.com/token",
        }
        return httpx2.Response(200, content=encode_json(doc))

    def client_factory(**kwargs: Any) -> httpx2.AsyncClient:
        seen_client_kwargs.append(dict(kwargs))
        kwargs["transport"] = httpx2.MockTransport(handler)
        return real_async_client(**kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", client_factory)
    config = await discover_oidc_provider("https://idp.example.com", timeout=5.5)

    assert seen_client_kwargs == [{"follow_redirects": False, "timeout": 5.5}]
    assert config.issuer == "https://idp.example.com"
    assert config.authorization_endpoint == "https://idp.example.com/authorize"
    assert config.token_endpoint == "https://idp.example.com/token"


@pytest.mark.anyio
@pytest.mark.parametrize("bad_timeout", [0, -1.5, False, True])
async def test_discover_oidc_provider_rejects_non_positive_timeout(bad_timeout: Any) -> None:
    with pytest.raises(ValueError, match="timeout"):
        await discover_oidc_provider("https://idp.example.com", timeout=bad_timeout)

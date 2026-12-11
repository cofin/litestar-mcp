"""Unit tests for OAuth 2.1 models, WWW-Authenticate header builder, SSRF/redirect guards, and PKCE S256."""

import base64
import hashlib
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.auth.models import (
    OAuthAuthConfig,
    OAuthMetadataConfig,
    ProtectedResourceMetadata,
    TokenVerificationError,
    VerifiedToken,
    build_www_authenticate_header,
)
from litestar_mcp.mcp.auth.security import (
    generate_pkce_pair,
    resolve_and_validate_url,
    validate_outbound_url,
    validate_redirect_uri,
    verify_pkce_s256,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class _StubVerifier:
    async def verify_token(self, token: str) -> VerifiedToken | None:
        if token == "test-token-placeholder":
            return VerifiedToken(subject="alice", scopes=("mcp:read",))
        return None


def test_pyproject_declares_oauth_optional_extra_and_includes_in_all() -> None:
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    optional_deps: dict[str, list[str]] = data["project"]["optional-dependencies"]

    assert optional_deps["oauth"] == ["pyjwt[crypto]>=2.10.1"]
    assert "pyjwt[crypto]>=2.10.1" in optional_deps["all"]
    extra_names = list(optional_deps.keys())
    assert extra_names == sorted(extra_names)


def test_auth_models_and_security_do_not_eagerly_import_jwt() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, litestar_mcp.mcp.auth.models, litestar_mcp.mcp.auth.security; "
                "assert 'jwt' not in sys.modules and 'cryptography' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_token_verification_error_defaults_and_custom_fields() -> None:
    default_err = TokenVerificationError("Token expired")
    assert isinstance(default_err, LitestarMCPError)
    assert str(default_err) == "Token expired"
    assert default_err.description == "Token expired"
    assert default_err.error == "invalid_token"
    assert default_err.status_code == 401
    assert default_err.required_scopes == ()

    scope_err = TokenVerificationError(
        "Missing scope",
        error="insufficient_scope",
        status_code=403,
        required_scopes=["mcp:read", "mcp:write", "mcp:read"],
    )
    assert scope_err.error == "insufficient_scope"
    assert scope_err.status_code == 403
    assert scope_err.required_scopes == ("mcp:read", "mcp:write")


@pytest.mark.parametrize(
    ("granted", "required", "expected"),
    [
        (("mcp:read", "mcp:write"), (), True),
        (("mcp:read", "mcp:write"), ("mcp:read",), True),
        (("mcp:read", "mcp:write"), ["mcp:write", "mcp:read"], True),
        (("mcp:read",), ("mcp:read", "mcp:write"), False),
        ((), ("mcp:read",), False),
    ],
)
def test_verified_token_has_scopes_and_serialization(
    granted: tuple[str, ...],
    required: tuple[str, ...] | list[str],
    expected: bool,
) -> None:
    token = VerifiedToken(
        subject="user-42",
        client_id="client-abc",
        scopes=granted,
        issuer="https://auth.example.com",
        audience=("https://api.example.com/mcp",),
        expires_at=1_900_000_000,
        claims={"sub": "user-42", "role": "editor"},
    )
    assert token.has_scopes(required) is expected
    encoded = encode_json(token)
    decoded = decode_json(encoded, target_type=VerifiedToken)
    assert decoded == token


def test_verified_token_has_scopes_rejects_bare_string() -> None:
    token = VerifiedToken(subject="alice", scopes=("r", "e", "a", "d"))
    with pytest.raises(TypeError, match="sequence of scope strings"):
        token.has_scopes("read")


def test_protected_resource_metadata_to_dict_defaults_and_optional_fields() -> None:
    minimal = ProtectedResourceMetadata(
        resource="https://api.example.com/mcp",
        authorization_servers=("https://auth.example.com",),
    )
    minimal_dict = minimal.to_dict()
    assert minimal_dict == {
        "resource": "https://api.example.com/mcp",
        "authorization_servers": ["https://auth.example.com"],
        "bearer_methods_supported": ["header"],
    }
    assert "scopes_supported" not in minimal_dict
    assert "resource_name" not in minimal_dict
    assert "resource_documentation" not in minimal_dict
    assert "jwks_uri" not in minimal_dict

    full = ProtectedResourceMetadata(
        resource="https://api.example.com/mcp",
        authorization_servers=("https://auth.example.com", "https://backup-auth.example.com"),
        scopes_supported=("mcp:read", "mcp:write"),
        bearer_methods_supported=("header", "body"),
        resource_name="Demo MCP Server",
        resource_documentation="https://docs.example.com/mcp",
        jwks_uri="https://api.example.com/.well-known/jwks.json",
    )
    assert full.to_dict() == {
        "resource": "https://api.example.com/mcp",
        "authorization_servers": ["https://auth.example.com", "https://backup-auth.example.com"],
        "bearer_methods_supported": ["header", "body"],
        "scopes_supported": ["mcp:read", "mcp:write"],
        "resource_name": "Demo MCP Server",
        "resource_documentation": "https://docs.example.com/mcp",
        "jwks_uri": "https://api.example.com/.well-known/jwks.json",
    }


@pytest.mark.parametrize(
    ("resource", "base_path", "expected"),
    [
        (
            "https://api.example.com/mcp",
            "/mcp",
            "https://api.example.com/.well-known/oauth-protected-resource/mcp",
        ),
        (
            "https://api.example.com/mcp",
            "/",
            "https://api.example.com/.well-known/oauth-protected-resource",
        ),
        (
            "https://api.example.com/api/v1/mcp",
            "/api/v1/mcp",
            "https://api.example.com/.well-known/oauth-protected-resource/api/v1/mcp",
        ),
        (
            "https://api.example.com/api/v1/mcp",
            "/api/v1/mcp/",
            "https://api.example.com/.well-known/oauth-protected-resource/api/v1/mcp",
        ),
        (
            "http://127.0.0.1:8000/mcp",
            "/mcp",
            "http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp",
        ),
    ],
)
def test_oauth_metadata_config_metadata_url_for(resource: str, base_path: str, expected: str) -> None:
    config = OAuthMetadataConfig(
        resource=resource,
        authorization_servers=["https://auth.example.com"],
    )
    assert config.metadata_url_for(base_path) == expected


def test_oauth_metadata_config_normalizes_sequences_and_builds_metadata() -> None:
    config = OAuthMetadataConfig(
        resource="https://api.example.com/mcp",
        authorization_servers=["https://auth.example.com", "https://auth.example.com"],
        scopes_supported=["mcp:read", "mcp:write", "mcp:read"],
        required_scopes=["mcp:read", "mcp:read"],
        bearer_methods_supported=["header", "header"],
        resource_name="MCP API",
        resource_documentation="https://docs.example.com/mcp#auth",
        jwks_uri="https://auth.example.com/jwks.json",
    )
    assert config.authorization_servers == ("https://auth.example.com",)
    assert config.scopes_supported == ("mcp:read", "mcp:write")
    assert config.required_scopes == ("mcp:read",)
    assert config.bearer_methods_supported == ("header",)

    metadata = config.to_metadata()
    assert metadata.resource == "https://api.example.com/mcp"
    assert metadata.authorization_servers == ("https://auth.example.com",)
    assert metadata.scopes_supported == ("mcp:read", "mcp:write")
    assert metadata.bearer_methods_supported == ("header",)
    assert metadata.resource_name == "MCP API"
    assert metadata.resource_documentation == "https://docs.example.com/mcp#auth"
    assert metadata.jwks_uri == "https://auth.example.com/jwks.json"


@pytest.mark.parametrize(
    ("resource", "auth_servers", "allow_insecure_http"),
    [
        ("http://127.0.0.1:8000/mcp", ["http://127.0.0.1:9000"], False),
        ("http://localhost:8000/mcp", ["http://localhost:9000"], False),
        ("http://[::1]:8000/mcp", ["http://[::1]:9000"], False),
        ("http://api.example.com/mcp", ["http://auth.example.com"], True),
    ],
)
def test_oauth_metadata_config_allows_loopback_or_explicit_insecure_http(
    resource: str,
    auth_servers: list[str],
    allow_insecure_http: bool,
) -> None:
    config = OAuthMetadataConfig(
        resource=resource,
        authorization_servers=auth_servers,
        allow_insecure_http=allow_insecure_http,
    )
    assert config.resource == resource
    assert config.authorization_servers == tuple(auth_servers)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resource": "https://api.example.com/mcp", "authorization_servers": ()},
        {"resource": "http://api.example.com/mcp", "authorization_servers": ("https://auth.example.com",)},
        {"resource": "https://api.example.com/mcp", "authorization_servers": ("http://auth.example.com",)},
        {"resource": "https://api.example.com/mcp#frag", "authorization_servers": ("https://auth.example.com",)},
        {"resource": "https://api.example.com/mcp#", "authorization_servers": ("https://auth.example.com",)},
        {"resource": "https://api.example.com/mcp", "authorization_servers": ("https://auth.example.com#frag",)},
        {"resource": "api.example.com/mcp", "authorization_servers": ("https://auth.example.com",)},
        {"resource": "https:///mcp", "authorization_servers": ("https://auth.example.com",)},
        {"resource": "https://api.example.com/mcp", "authorization_servers": ("ftp://auth.example.com",)},
        {"resource": "https://user:pass@api.example.com/mcp", "authorization_servers": ("https://auth.example.com",)},
        {
            "resource": "https://api.example.com/mcp",
            "authorization_servers": ("https://auth.example.com",),
            "bearer_methods_supported": ("header", "query"),
        },
        {
            "resource": "https://api.example.com/mcp",
            "authorization_servers": ("https://auth.example.com",),
            "bearer_methods_supported": ("QUERY",),
        },
        {
            "resource": "https://api.example.com/mcp",
            "authorization_servers": ("https://auth.example.com",),
            "bearer_methods_supported": (),
        },
        {
            "resource": "https://api.example.com/mcp",
            "authorization_servers": ("https://auth.example.com",),
            "jwks_uri": "http://auth.example.com/jwks.json",
        },
    ],
)
def test_oauth_metadata_config_rejects_invalid_configuration(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        OAuthMetadataConfig(**kwargs)


def test_oauth_metadata_config_rejects_bare_string_sequences() -> None:
    with pytest.raises(TypeError, match="authorization_servers"):
        OAuthMetadataConfig(
            resource="https://api.example.com/mcp",
            authorization_servers="https://auth.example.com",
        )


def test_oauth_auth_config_defaults_and_fields() -> None:
    metadata = OAuthMetadataConfig(
        resource="https://api.example.com/mcp",
        authorization_servers=("https://auth.example.com",),
    )
    verifier = _StubVerifier()
    auth_config = OAuthAuthConfig(verifier=verifier, metadata=metadata, realm="mcp")
    assert auth_config.verifier is verifier
    assert auth_config.metadata == metadata
    assert auth_config.proxy is None
    assert auth_config.realm == "mcp"
    assert auth_config.advertise_root_metadata is True
    assert auth_config.advertise_scoped_metadata is True


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource/mcp"},
            'Bearer resource_metadata="https://api.example.com/.well-known/oauth-protected-resource/mcp"',
        ),
        (
            {
                "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource/mcp",
                "realm": "mcp-prod",
                "error": "insufficient_scope",
                "error_description": 'Requires "admin" \\ write access',
                "scope": ("mcp:read", "mcp:write"),
            },
            (
                'Bearer realm="mcp-prod", '
                'error="insufficient_scope", '
                'error_description="Requires \\"admin\\" \\\\ write access", '
                'scope="mcp:read mcp:write", '
                'resource_metadata="https://api.example.com/.well-known/oauth-protected-resource/mcp"'
            ),
        ),
        (
            {
                "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
                "error": "invalid_token",
                "scope": (),
            },
            (
                'Bearer error="invalid_token", '
                'resource_metadata="https://api.example.com/.well-known/oauth-protected-resource"'
            ),
        ),
    ],
)
def test_build_www_authenticate_header_formatting_and_escaping(kwargs: dict[str, Any], expected: str) -> None:
    assert build_www_authenticate_header(**kwargs) == expected


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resource_metadata": "https://api.example.com\r\nX-Injected: 1"},
        {"resource_metadata": ""},
        {
            "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
            "realm": "bad\nrealm",
        },
        {
            "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
            "error": "invalid_token\r",
        },
        {
            "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
            "error_description": "line1\nline2",
        },
        {
            "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
            "scope": ("mcp:read", "mcp:write\r\nX-Evil: 1"),
        },
        {
            "resource_metadata": "https://api.example.com/.well-known/oauth-protected-resource",
            "error_description": "null\x00byte",
        },
    ],
)
def test_build_www_authenticate_header_rejects_control_characters(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        build_www_authenticate_header(**kwargs)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://169.254.169.254/latest",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://[::ffff:169.254.169.254]/x",
        "https://[::ffff:127.0.0.1]/x",
        "https://100.64.0.1/x",
        "https://10.0.0.1/x",
        "https://172.16.0.1/x",
        "https://192.168.1.1/x",
        "https://[fe80::1]/x",
        "https://[fc00::1]/x",
        "https://0.0.0.0/x",
        "https://[::]/x",
        "https://224.0.0.1/x",
        "https://127.1/x",
        "https://localhost/x",
        "https://sub.localhost/x",
        "https://user:pass@example.com",
        "https://@example.com",
        "https://example.com/jwks#frag",
        "https://example.com/jwks#",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "",
        "https://example.com/bad\r\npath",
    ],
)
def test_validate_outbound_url_blocks_unsafe_targets(url: str) -> None:
    with pytest.raises(ValueError):
        validate_outbound_url(url)


@pytest.mark.parametrize(
    ("url", "allow_insecure_http", "allow_private_networks"),
    [
        ("https://auth.example.com/.well-known/openid-configuration", False, False),
        ("https://93.184.216.34/jwks.json", False, False),
        ("https://[2001:4860:4860::8888]/jwks.json", False, False),
        ("http://auth.example.com/jwks.json", True, False),
        ("https://127.0.0.1:8443/jwks.json", False, True),
        ("http://127.0.0.1:8000/jwks.json", True, True),
        ("http://169.254.169.254/latest", True, True),
    ],
)
def test_validate_outbound_url_accepts_permitted_targets(
    url: str,
    allow_insecure_http: bool,
    allow_private_networks: bool,
) -> None:
    assert (
        validate_outbound_url(
            url,
            allow_insecure_http=allow_insecure_http,
            allow_private_networks=allow_private_networks,
        )
        == url
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["169.254.169.254"],
        ["10.0.0.1"],
        ["100.64.0.1"],
        ["127.0.0.1"],
        ["::1"],
        ["fe80::1"],
        ["::ffff:169.254.169.254"],
        ["::ffff:127.0.0.1"],
        ["93.184.216.34", "10.0.0.1"],
    ],
)
async def test_resolve_and_validate_url_blocks_private_dns_resolutions(
    monkeypatch: pytest.MonkeyPatch,
    resolved_ips: list[str],
) -> None:
    def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port),
            )
            for ip in resolved_ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="disallowed IP"):
        await resolve_and_validate_url("https://rebind.example.com/jwks.json")


@pytest.mark.anyio
async def test_resolve_and_validate_url_accepts_public_dns_and_rejects_resolution_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_public_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_public_getaddrinfo)
    result = await resolve_and_validate_url("https://idp.example.com/.well-known/openid-configuration")
    assert result == "https://idp.example.com/.well-known/openid-configuration"

    def fake_failing_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        msg = "Name or service not known"
        raise socket.gaierror(msg)

    monkeypatch.setattr(socket, "getaddrinfo", fake_failing_getaddrinfo)
    with pytest.raises(ValueError, match="Failed to resolve"):
        await resolve_and_validate_url("https://nonexistent.example.invalid/jwks")

    allowed = await resolve_and_validate_url(
        "http://127.0.0.1:8080/jwks",
        allow_insecure_http=True,
        allow_private_networks=True,
    )
    assert allowed == "http://127.0.0.1:8080/jwks"


@pytest.mark.parametrize(
    ("uri", "allowed_uris", "allowed_hosts", "allow_loopback_http"),
    [
        ("https://app.example.com/callback", ("https://app.example.com/callback",), (), False),
        ("myapp://oauth/callback", ("myapp://oauth/callback",), (), False),
        ("https://app.example.com/oauth/cb", (), ("app.example.com",), False),
        ("https://APP.EXAMPLE.COM:8443/cb", (), ("app.example.com",), False),
        ("http://127.0.0.1:8080/callback", (), (), True),
        ("http://127.0.0.1/callback", (), (), True),
        ("http://[::1]:5173/callback", (), (), True),
        ("http://localhost:3000/callback", (), (), True),
    ],
)
def test_validate_redirect_uri_accepts_allowlisted_and_loopback_uris(
    uri: str,
    allowed_uris: tuple[str, ...],
    allowed_hosts: tuple[str, ...],
    allow_loopback_http: bool,
) -> None:
    assert (
        validate_redirect_uri(
            uri,
            allowed_redirect_uris=allowed_uris,
            allowed_redirect_hosts=allowed_hosts,
            allow_loopback_http=allow_loopback_http,
        )
        == uri
    )


@pytest.mark.parametrize(
    ("uri", "allowed_uris", "allowed_hosts", "allow_loopback_http"),
    [
        (
            "https://app.example.com/callback#frag",
            ("https://app.example.com/callback#frag",),
            ("app.example.com",),
            True,
        ),
        ("http://127.0.0.1:8080/callback#", (), (), True),
        ("https://*.example.com/callback", (), ("*.example.com",), True),
        ("https://app.example.com/*", (), ("app.example.com",), True),
        ("http://127.0.0.1:8080/*", (), (), True),
        ("https://user:pass@app.example.com/callback", (), ("app.example.com",), True),
        ("http://127.0.0.1@evil.example.com/cb", (), (), True),
        ("javascript:alert(1)", ("javascript:alert(1)",), (), True),
        ("data:text/html,<script>alert(1)</script>", ("data:text/html,<script>alert(1)</script>",), (), True),
        ("https://evil.example.com/callback", (), ("app.example.com",), True),
        ("https://app.example.com.evil.com/callback", (), ("app.example.com",), True),
        ("http://app.example.com/callback", (), ("app.example.com",), True),
        ("http://127.0.0.1:8080/callback", (), (), False),
        ("http://[::1]:5173/callback", (), (), False),
        ("http://localhost:3000/callback", (), (), False),
        ("", (), ("app.example.com",), True),
    ],
)
def test_validate_redirect_uri_rejects_disallowed_or_unsafe_uris(
    uri: str,
    allowed_uris: tuple[str, ...],
    allowed_hosts: tuple[str, ...],
    allow_loopback_http: bool,
) -> None:
    with pytest.raises(ValueError):
        validate_redirect_uri(
            uri,
            allowed_redirect_uris=allowed_uris,
            allowed_redirect_hosts=allowed_hosts,
            allow_loopback_http=allow_loopback_http,
        )


@pytest.mark.parametrize("length", [43, 64, 128])
def test_generate_pkce_pair_and_verify_s256_round_trip(length: int) -> None:
    verifier, challenge = generate_pkce_pair(length)
    assert len(verifier) == length
    assert "=" not in challenge
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    )
    assert challenge == expected_challenge
    assert verify_pkce_s256(verifier, challenge) is True


@pytest.mark.parametrize("invalid_length", [0, -1, 42, 129, True, False])
def test_generate_pkce_pair_rejects_out_of_bounds_length(invalid_length: int) -> None:
    with pytest.raises(ValueError):
        generate_pkce_pair(invalid_length)


@pytest.mark.parametrize(
    ("verifier", "challenge"),
    [
        ("a" * 42, base64.urlsafe_b64encode(hashlib.sha256(b"a" * 42).digest()).rstrip(b"=").decode("ascii")),
        ("a" * 129, base64.urlsafe_b64encode(hashlib.sha256(b"a" * 129).digest()).rstrip(b"=").decode("ascii")),
        (
            "invalid+char" + "a" * 40,
            base64.urlsafe_b64encode(hashlib.sha256(("invalid+char" + "a" * 40).encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii"),
        ),
        (
            "invalid/char" + "a" * 40,
            base64.urlsafe_b64encode(hashlib.sha256(("invalid/char" + "a" * 40).encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii"),
        ),
        (
            "invalid char" + "a" * 40,
            base64.urlsafe_b64encode(hashlib.sha256(("invalid char" + "a" * 40).encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii"),
        ),
        (
            "a" * 43 + "\n",
            base64.urlsafe_b64encode(hashlib.sha256(("a" * 43 + "\n").encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii"),
        ),
        (
            "a" * 43,
            base64.urlsafe_b64encode(hashlib.sha256(b"a" * 43).digest()).decode("ascii"),
        ),
        ("a" * 43, "tampered-challenge"),
        ("", ""),
    ],
)
def test_verify_pkce_s256_rejects_invalid_verifiers_and_tampered_challenges(verifier: str, challenge: str) -> None:
    assert verify_pkce_s256(verifier, challenge) is False

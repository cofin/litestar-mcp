"""Unit tests for OAuth 2.1 bearer token verifiers (static, introspection, and lazy JWT/JWKS)."""

import base64
import importlib
import json
import socket
import sys
import time
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import encode_json
from litestar_mcp.mcp.auth.models import VerifiedToken
from litestar_mcp.mcp.auth.verifiers import (
    IntrospectionTokenVerifier,
    JWTVerifier,
    StaticTokenVerifier,
    TokenVerifier,
)


def _patch_public_dns(monkeypatch: pytest.MonkeyPatch, ip: str = "93.184.216.34") -> None:
    def fake_getaddrinfo(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _generate_rsa_keypair() -> tuple[rsa.RSAPrivateKey, bytes, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    jwk_dict: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    return private_key, public_pem, jwk_dict


def _generate_ec_keypair() -> tuple[ec.EllipticCurvePrivateKey, bytes, dict[str, Any]]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    jwk_dict: dict[str, Any] = json.loads(ECAlgorithm.to_jwk(private_key.public_key()))
    return private_key, public_pem, jwk_dict


def _make_unsigned_jwt(claims: dict[str, Any]) -> str:
    header_b64 = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode("ascii")
    payload_b64 = base64.urlsafe_b64encode(encode_json(claims)).rstrip(b"=").decode("ascii")
    return f"{header_b64}.{payload_b64}."


def test_verifiers_module_does_not_eagerly_import_jwt() -> None:
    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod in {"jwt", "cryptography", "litestar_mcp.mcp.auth.verifiers"}
        or mod.startswith(("jwt.", "cryptography."))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        module = importlib.import_module("litestar_mcp.mcp.auth.verifiers")
        assert hasattr(module, "JWTVerifier")
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
    finally:
        sys.modules.update(saved_modules)


def test_jwt_verifier_raises_missing_dependency_when_pyjwt_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "jwt", None)
    with pytest.raises(MissingDependencyError) as exc_info:
        JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
        )
    assert exc_info.value.package == "pyjwt"
    assert exc_info.value.install_package == "pyjwt[crypto]"
    assert exc_info.value.extra == "oauth"


@pytest.mark.anyio
async def test_static_token_verifier_valid_expired_unknown_and_dict_normalization() -> None:
    now = int(time.time())
    verifier = StaticTokenVerifier(
        {
            "test-token-placeholder": VerifiedToken(
                subject="alice",
                client_id="cli-1",
                scopes=("mcp:read", "mcp:write"),
                issuer="https://auth.example.com",
                audience=("https://api.example.com/mcp",),
                expires_at=now + 3600,
            ),
            "dict-token-placeholder": {
                "sub": "bob",
                "scope": "mcp:read mcp:admin",
                "scp": ["mcp:admin", "mcp:tools"],
                "iss": "https://auth.example.com",
                "aud": "https://api.example.com/mcp",
                "exp": now + 1800,
                "tenant": "acme",
            },
            "expired-token-placeholder": VerifiedToken(
                subject="carol",
                expires_at=now - 60,
            ),
        }
    )

    assert isinstance(verifier, TokenVerifier)

    verified_alice = await verifier.verify_token("test-token-placeholder")
    assert verified_alice is not None
    assert verified_alice.subject == "alice"
    assert verified_alice.client_id == "cli-1"
    assert verified_alice.scopes == ("mcp:read", "mcp:write")

    verified_bob = await verifier.verify_token("dict-token-placeholder")
    assert verified_bob is not None
    assert verified_bob.subject == "bob"
    assert verified_bob.scopes == ("mcp:read", "mcp:admin", "mcp:tools")
    assert verified_bob.issuer == "https://auth.example.com"
    assert verified_bob.audience == ("https://api.example.com/mcp",)
    assert verified_bob.claims == {"tenant": "acme"}

    assert await verifier.verify_token("expired-token-placeholder") is None
    assert await verifier.verify_token("unknown-token-placeholder") is None
    assert await verifier.verify_token("") is None
    assert await verifier.verify_token("   ") is None


@pytest.mark.parametrize(
    ("tokens_arg", "exc_type"),
    [
        (["not-a-mapping"], TypeError),
        ({"": {"subject": "alice"}}, ValueError),
        ({"   ": {"subject": "alice"}}, ValueError),
        ({"tok": "not-a-record"}, TypeError),
        ({"tok": {"scopes": ["mcp:read"]}}, ValueError),
        ({"tok": {"subject": "alice", "expires_at": True}}, ValueError),
        ({"tok": {"subject": "alice", "scopes": [123]}}, ValueError),
    ],
)
def test_static_token_verifier_rejects_invalid_inputs(tokens_arg: Any, exc_type: type[Exception]) -> None:
    with pytest.raises(exc_type):
        StaticTokenVerifier(tokens_arg)


@pytest.mark.anyio
async def test_introspection_verifier_active_token_basic_auth_and_subject_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)
    seen_requests: list[httpx2.Request] = []
    future_exp = int(time.time()) + 600

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(request)
        return httpx2.Response(
            200,
            content=encode_json(
                {
                    "active": True,
                    "sub": "user-123",
                    "client_id": "mcp-client",
                    "scope": "mcp:read mcp:write",
                    "scp": ["mcp:write", "mcp:tools"],
                    "iss": "https://auth.example.com",
                    "aud": ["https://api.example.com/mcp", "https://other.example.com"],
                    "exp": future_exp,
                }
            ),
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        verifier = IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth/introspect",
            client_id="resource-server",
            client_secret="test-secret-placeholder",
            expected_issuer="https://auth.example.com",
            expected_audience="https://api.example.com/mcp",
            headers={"X-Custom": "1"},
            http_client=client,
        )
        assert isinstance(verifier, TokenVerifier)
        verified = await verifier.verify_token("test-token-placeholder")

    assert verified is not None
    assert verified.subject == "user-123"
    assert verified.client_id == "mcp-client"
    assert verified.scopes == ("mcp:read", "mcp:write", "mcp:tools")
    assert verified.issuer == "https://auth.example.com"
    assert verified.audience == ("https://api.example.com/mcp", "https://other.example.com")
    assert verified.expires_at == future_exp
    assert len(seen_requests) == 1
    assert seen_requests[0].method == "POST"
    assert seen_requests[0].headers.get("x-custom") == "1"
    expected_basic = base64.b64encode(b"resource-server:test-secret-placeholder").decode("ascii")
    assert seen_requests[0].headers.get("authorization") == f"Basic {expected_basic}"
    assert b"token=test-token-placeholder" in seen_requests[0].content


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "expected_subject"),
    [
        ({"active": True, "username": "svc-user", "aud": "https://api.example.com/mcp"}, "svc-user"),
        ({"active": True, "client_id": "svc-client", "aud": "https://api.example.com/mcp"}, "svc-client"),
    ],
)
async def test_introspection_verifier_subject_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_subject: str,
) -> None:
    _patch_public_dns(monkeypatch)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=encode_json(payload))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        verifier = IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth/introspect",
            expected_audience=("https://api.example.com/mcp",),
            http_client=client,
        )
        verified = await verifier.verify_token("test-token-placeholder")

    assert verified is not None
    assert verified.subject == expected_subject


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_code", "raw_body"),
    [
        (500, b"internal server error"),
        (401, b'{"error":"invalid_client"}'),
        (302, b""),
        (200, b"not-valid-json"),
        (200, b"[]"),
        (200, encode_json({"active": False, "sub": "alice"})),
        (200, encode_json({"active": "true", "sub": "alice"})),
        (200, encode_json({"active": True, "sub": "alice", "exp": True})),
        (200, encode_json({"active": True, "sub": "alice", "exp": 1_000_000_000})),
        (
            200,
            encode_json(
                {
                    "active": True,
                    "sub": "alice",
                    "iss": "https://wrong.example.com",
                    "aud": "https://api.example.com/mcp",
                }
            ),
        ),
        (
            200,
            encode_json(
                {
                    "active": True,
                    "sub": "alice",
                    "iss": "https://auth.example.com",
                    "aud": "https://wrong-aud.example.com",
                }
            ),
        ),
        (200, encode_json({"active": True, "sub": "alice", "iss": "https://auth.example.com", "aud": 12345})),
        (200, encode_json({"active": True, "iss": "https://auth.example.com", "aud": "https://api.example.com/mcp"})),
    ],
)
async def test_introspection_verifier_rejects_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    raw_body: bytes,
) -> None:
    _patch_public_dns(monkeypatch)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        headers = {"location": "https://evil.example.com/introspect"} if status_code == 302 else {}
        return httpx2.Response(status_code, content=raw_body, headers=headers)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        follow_redirects=True,
    ) as client:
        verifier = IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth/introspect",
            expected_issuer="https://auth.example.com",
            expected_audience="https://api.example.com/mcp",
            http_client=client,
        )
        result = await verifier.verify_token("test-token-placeholder")

    assert result is None


@pytest.mark.anyio
async def test_introspection_verifier_handles_network_error_and_ssrf_dns_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)

    def failing_handler(request: httpx2.Request) -> httpx2.Response:
        msg = "timeout"
        raise httpx2.ConnectTimeout(msg, request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(failing_handler)) as client:
        verifier = IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth/introspect",
            http_client=client,
        )
        assert await verifier.verify_token("test-token-placeholder") is None
        assert await verifier.verify_token("   ") is None

    _patch_public_dns(monkeypatch, ip="127.0.0.1")
    called = False

    def should_not_send(_request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(200, content=b'{"active": true, "sub": "alice"}')

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(should_not_send)) as client:
        ssrf_verifier = IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth/introspect",
            http_client=client,
        )
        with pytest.raises(ValueError, match="disallowed IP"):
            await ssrf_verifier.verify_token("test-token-placeholder")

    assert called is False


def test_introspection_verifier_validates_constructor_args() -> None:
    with pytest.raises(ValueError, match="https"):
        IntrospectionTokenVerifier(introspection_url="http://auth.example.com/introspect")
    with pytest.raises(ValueError, match="disallowed"):
        IntrospectionTokenVerifier(introspection_url="https://127.0.0.1/introspect")
    with pytest.raises(ValueError, match="timeout"):
        IntrospectionTokenVerifier(introspection_url="https://auth.example.com/introspect", timeout=0)
    with pytest.raises(ValueError, match="client_id"):
        IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/introspect",
            client_secret="test-secret-placeholder",
        )


@pytest.mark.anyio
async def test_jwt_verifier_static_pem_and_jwk_mapping() -> None:
    private_key, public_pem, jwk_dict = _generate_rsa_keypair()
    exp = int(time.time()) + 300
    token = jwt.encode(
        {
            "sub": "alice",
            "iss": "https://auth.example.com",
            "aud": "https://api.example.com/mcp",
            "exp": exp,
            "scope": "mcp:read mcp:write",
            "scp": ["mcp:write", "mcp:tools"],
            "azp": "cli-app",
        },
        private_key,
        algorithm="RS256",
    )

    pem_verifier = JWTVerifier(
        issuer="https://auth.example.com",
        audience="https://api.example.com/mcp",
        public_key=public_pem,
    )
    assert isinstance(pem_verifier, TokenVerifier)
    verified_pem = await pem_verifier.verify_token(token)
    assert verified_pem is not None
    assert verified_pem.subject == "alice"
    assert verified_pem.client_id == "cli-app"
    assert verified_pem.scopes == ("mcp:read", "mcp:write", "mcp:tools")
    assert verified_pem.issuer == "https://auth.example.com"
    assert verified_pem.audience == ("https://api.example.com/mcp",)
    assert verified_pem.expires_at == exp

    jwk_verifier = JWTVerifier(
        issuer="https://auth.example.com",
        audience=["https://api.example.com/mcp"],
        public_key=jwk_dict,
    )
    verified_jwk = await jwk_verifier.verify_token(token)
    assert verified_jwk is not None
    assert verified_jwk.subject == "alice"


def _make_rsa_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    sub: str = "alice",
    kid: str | None = None,
    scope: str | None = None,
) -> str:
    claims: dict[str, Any] = {
        "sub": sub,
        "iss": "https://auth.example.com",
        "aud": "https://api.example.com/mcp",
        "exp": int(time.time()) + 300,
    }
    if scope is not None:
        claims["scope"] = scope
    headers = {"kid": kid} if kid is not None else None
    return jwt.encode(claims, private_key, algorithm="RS256", headers=headers)


@pytest.mark.anyio
async def test_jwt_verifier_jwks_fetch_cache_hit_and_kid_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)
    key1, _, jwk1 = _generate_rsa_keypair()
    key2, _, jwk2 = _generate_ec_keypair()
    jwk1["kid"] = "key-1"
    jwk1["use"] = "sig"
    jwk2["kid"] = "key-2"
    jwk2["use"] = "sig"

    jwks_state = {"keys": [jwk1]}
    fetch_count = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal fetch_count
        fetch_count += 1
        return httpx2.Response(200, content=encode_json(jwks_state))

    now_monotonic = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now_monotonic)

    exp = int(time.time()) + 300
    token_k1 = _make_rsa_jwt(key1, sub="alice", kid="key-1", scope="mcp:read")
    token_k2 = jwt.encode(
        {
            "sub": "carol",
            "iss": "https://auth.example.com",
            "aud": "https://api.example.com/mcp",
            "exp": exp,
            "scope": "mcp:admin",
        },
        key2,
        algorithm="ES256",
        headers={"kid": "key-2"},
    )
    token_unknown_kid = jwt.encode(
        {
            "sub": "dave",
            "iss": "https://auth.example.com",
            "aud": "https://api.example.com/mcp",
            "exp": exp,
        },
        key2,
        algorithm="ES256",
        headers={"kid": "unknown-kid"},
    )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        verifier = JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
            jwks_cache_ttl_seconds=300.0,
            jwks_min_refresh_interval_seconds=5.0,
            http_client=client,
        )

        first = await verifier.verify_token(token_k1)
        assert first is not None
        assert first.subject == "alice"
        assert fetch_count == 1

        second = await verifier.verify_token(token_k1)
        assert second is not None
        assert fetch_count == 1

        jwks_state = {"keys": [jwk1, jwk2]}
        now_monotonic = 1002.0
        assert await verifier.verify_token(token_k2) is None
        assert fetch_count == 1

        now_monotonic = 1010.0
        rotated = await verifier.verify_token(token_k2)
        assert rotated is not None
        assert rotated.subject == "carol"
        assert rotated.scopes == ("mcp:admin",)
        assert fetch_count == 2

        now_monotonic = 1020.0
        assert await verifier.verify_token(token_unknown_kid) is None
        assert fetch_count == 3

        now_monotonic = 1500.0
        ttl_refreshed = await verifier.verify_token(token_k2)
        assert ttl_refreshed is not None
        assert fetch_count == 4


@pytest.mark.anyio
async def test_jwt_verifier_jwks_lone_signing_key_ignores_enc_and_rejects_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_public_dns(monkeypatch)
    key1, _, jwk1 = _generate_rsa_keypair()
    _, _, jwk2 = _generate_ec_keypair()
    _, _, jwk_enc = _generate_rsa_keypair()

    jwk1["kid"] = "key-1"
    jwk1["use"] = "sig"
    jwk2["kid"] = "key-2"
    jwk2["use"] = "sig"
    jwk_enc["kid"] = "enc-1"
    jwk_enc["use"] = "enc"

    jwks_state = {"keys": [jwk1, jwk_enc]}
    now_monotonic = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now_monotonic)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=encode_json(jwks_state))

    token_no_kid = _make_rsa_jwt(key1, sub="bob", kid=None)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        verifier = JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
            jwks_cache_ttl_seconds=10.0,
            http_client=client,
        )

        verified = await verifier.verify_token(token_no_kid)
        assert verified is not None
        assert verified.subject == "bob"

        jwks_state = {"keys": [jwk1, jwk2]}
        now_monotonic = 1020.0
        assert await verifier.verify_token(token_no_kid) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "expired_exp",
        "wrong_iss",
        "wrong_aud",
        "missing_sub",
        "missing_exp",
        "missing_iss",
        "missing_aud",
        "tampered_signature",
        "alg_none",
        "malformed_token",
        "empty_token",
    ],
)
async def test_jwt_verifier_rejection_matrix(case: str) -> None:
    private_key, public_pem, _ = _generate_rsa_keypair()
    other_key, _, _ = _generate_rsa_keypair()
    verifier = JWTVerifier(
        issuer="https://auth.example.com",
        audience="https://api.example.com/mcp",
        public_key=public_pem,
        leeway_seconds=5.0,
    )

    now = int(time.time())
    base_claims: dict[str, Any] = {
        "sub": "alice",
        "iss": "https://auth.example.com",
        "aud": "https://api.example.com/mcp",
        "exp": now + 300,
    }

    token: str
    if case == "expired_exp":
        base_claims["exp"] = now - 120
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "wrong_iss":
        base_claims["iss"] = "https://evil.example.com"
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "wrong_aud":
        base_claims["aud"] = "https://other.example.com/mcp"
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "missing_sub":
        base_claims.pop("sub")
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "missing_exp":
        base_claims.pop("exp")
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "missing_iss":
        base_claims.pop("iss")
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "missing_aud":
        base_claims.pop("aud")
        token = jwt.encode(base_claims, private_key, algorithm="RS256")
    elif case == "tampered_signature":
        token = jwt.encode(base_claims, other_key, algorithm="RS256")
    elif case == "alg_none":
        token = _make_unsigned_jwt(base_claims)
    elif case == "malformed_token":
        token = "not.a.jwt.at.all"
    else:
        token = "   "

    assert await verifier.verify_token(token) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"algorithms": ("none",), "public_key": "dummy-pem"},
        {"algorithms": ("HS256", "NoNe"), "public_key": "dummy-pem"},
        {"algorithms": (), "public_key": "dummy-pem"},
        {},
        {"jwks_uri": "https://auth.example.com/jwks.json", "public_key": "dummy-pem"},
        {"jwks_uri": "https://auth.example.com/jwks.json", "jwks_cache_ttl_seconds": 0},
        {"jwks_uri": "https://auth.example.com/jwks.json", "jwks_min_refresh_interval_seconds": -1},
        {"jwks_uri": "https://auth.example.com/jwks.json", "leeway_seconds": 0},
        {"jwks_uri": "https://auth.example.com/jwks.json", "timeout": 0},
        {"jwks_uri": "http://auth.example.com/jwks.json"},
        {"jwks_uri": "https://127.0.0.1/jwks.json"},
        {"public_key": "   "},
    ],
)
def test_jwt_verifier_rejects_unsafe_constructor_arguments(kwargs: dict[str, Any]) -> None:
    params: dict[str, Any] = {
        "issuer": "https://auth.example.com",
        "audience": "https://api.example.com/mcp",
    }
    params.update(kwargs)
    with pytest.raises(ValueError):
        JWTVerifier(**params)


@pytest.mark.anyio
async def test_jwt_verifier_jwks_handles_http_errors_and_ssrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_public_dns(monkeypatch)
    key1, _, _ = _generate_rsa_keypair()
    token = jwt.encode(
        {
            "sub": "alice",
            "iss": "https://auth.example.com",
            "aud": "https://api.example.com/mcp",
            "exp": int(time.time()) + 300,
        },
        key1,
        algorithm="RS256",
        headers={"kid": "key-1"},
    )

    def error_handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, content=b"unavailable")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(error_handler)) as client:
        verifier = JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
            http_client=client,
        )
        assert await verifier.verify_token(token) is None

    _patch_public_dns(monkeypatch, ip="169.254.169.254")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(error_handler)) as client:
        ssrf_verifier = JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
            http_client=client,
        )
        with pytest.raises(ValueError, match="disallowed IP"):
            await ssrf_verifier.verify_token(token)


@pytest.mark.anyio
async def test_jwt_verifier_throttles_jwks_outage_refresh_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_public_dns(monkeypatch)
    key1, _, jwk1 = _generate_rsa_keypair()
    key2, _, jwk2 = _generate_ec_keypair()
    jwk1["kid"] = "key-1"
    jwk1["use"] = "sig"
    jwk2["kid"] = "key-2"
    jwk2["use"] = "sig"

    jwks_available = True
    jwks_payload = {"keys": [jwk1]}
    fetch_count = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal fetch_count
        fetch_count += 1
        if not jwks_available:
            return httpx2.Response(503, content=b"unavailable")
        return httpx2.Response(200, content=encode_json(jwks_payload))

    now_monotonic = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now_monotonic)

    token_k1 = _make_rsa_jwt(key1, sub="alice", kid="key-1")
    token_unknown = _make_rsa_jwt(key1, sub="alice", kid="unknown-kid")
    token_k2 = jwt.encode(
        {
            "sub": "carol",
            "iss": "https://auth.example.com",
            "aud": "https://api.example.com/mcp",
            "exp": int(time.time()) + 300,
        },
        key2,
        algorithm="ES256",
        headers={"kid": "key-2"},
    )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        verifier = JWTVerifier(
            issuer="https://auth.example.com",
            audience="https://api.example.com/mcp",
            jwks_uri="https://auth.example.com/.well-known/jwks.json",
            jwks_cache_ttl_seconds=300.0,
            jwks_min_refresh_interval_seconds=10.0,
            http_client=client,
        )

        assert await verifier.verify_token(token_k1) is not None
        assert fetch_count == 1

        jwks_available = False
        now_monotonic = 1020.0
        assert await verifier.verify_token(token_unknown) is None
        assert fetch_count == 2

        now_monotonic = 1021.0
        assert await verifier.verify_token(token_unknown) is None
        assert fetch_count == 2
        assert await verifier.verify_token(token_k1) is not None
        assert fetch_count == 2

        now_monotonic = 1029.0
        assert await verifier.verify_token(token_unknown) is None
        assert fetch_count == 2

        jwks_available = True
        jwks_payload = {"keys": [jwk1, jwk2]}
        now_monotonic = 1031.0
        verified_k2 = await verifier.verify_token(token_k2)
        assert verified_k2 is not None
        assert verified_k2.subject == "carol"
        assert fetch_count == 3

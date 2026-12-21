"""Unit tests for classifier primitives, ProviderTransport JSON helpers, and Decisions classifiers."""

import builtins
import contextlib
import importlib
import sys
import types
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from typing import Any

import httpx2
import pytest

from litestar_mcp.agent.classifiers._types import (
    MAX_CHOICE_OPTIONS,
    MAX_CLASSIFIER_QUESTIONS,
    MAX_SCORE_LEVELS,
    Binary,
    BinaryAnswer,
    Choice,
    ChoiceAnswer,
    Classifier,
    ClassifierResponse,
    Question,
    RefusalAnswer,
    Score,
    ScoreAnswer,
    _decode_answer,
    _extract_float,
    validate_questions,
)
from litestar_mcp.agent.classifiers.gemini import GeminiDecisionsClassifier
from litestar_mcp.agent.classifiers.llm import LlmClassifier
from litestar_mcp.agent.classifiers.openai import OpenAIDecisionsClassifier
from litestar_mcp.agent.classifiers.typesafe import TypesafeDecisionsClassifier
from litestar_mcp.agent.models import GenerationOptions, MockModelClient, ModelDelta
from litestar_mcp.agent.providers._http import ProviderHTTPError, ProviderStreamError, ProviderTransport
from litestar_mcp.agent.providers.google import GoogleProvider
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import decode_json, encode_json


def _mock_client(handler: Callable[[httpx2.Request], httpx2.Response]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def _json_response(payload: Any, *, status_code: int = 200) -> httpx2.Response:
    return httpx2.Response(
        status_code,
        headers={"content-type": "application/json"},
        content=encode_json(payload),
    )


@pytest.mark.parametrize(
    ("factory", "pattern"),
    [
        (lambda: Choice(labels=["only_one"]), "between 2 and 255"),
        (lambda: Choice(labels=[f"l{i}" for i in range(MAX_CHOICE_OPTIONS + 1)]), "between 2 and 255"),
        (lambda: Choice(labels=["a", ""]), "non-empty strings"),
        (lambda: Choice(labels=["a", "   "]), "non-empty strings"),
        (lambda: Choice(labels=["dup", "dup"]), "unique"),
        (lambda: Choice(labels=["a", "b"], criteria={"missing": "desc"}), "match declared labels"),
        (lambda: Binary(threshold=-0.01), "numeric float between 0.0 and 1.0"),
        (lambda: Binary(threshold=1.01), "numeric float between 0.0 and 1.0"),
        (lambda: Binary(threshold=float("nan")), "numeric float between 0.0 and 1.0"),
        (lambda: Binary(threshold=True), "numeric float between 0.0 and 1.0"),
        (lambda: Score(levels=["only_one"]), "between 2 and 255"),
        (lambda: Score(levels=[f"s{i}" for i in range(MAX_SCORE_LEVELS + 1)]), "between 2 and 255"),
        (lambda: Score(levels=["low", ""]), "non-empty strings"),
    ],
)
def test_question_struct_validation_errors(factory: Callable[[], Any], pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        factory()


@pytest.mark.parametrize(
    ("questions", "exc_type", "pattern"),
    [
        ({}, ValueError, "between 1 and 1000"),
        ({f"q{i}": Binary() for i in range(MAX_CLASSIFIER_QUESTIONS + 1)}, ValueError, "between 1 and 1000"),
        ({"": Binary()}, ValueError, "non-empty strings"),
        ({"   ": Binary()}, ValueError, "non-empty strings"),
        ({"bad": "not-a-question"}, TypeError, "Unsupported question type"),
    ],
)
def test_validate_questions_errors(questions: dict[str, Any], exc_type: type[Exception], pattern: str) -> None:
    with pytest.raises(exc_type, match=pattern):
        validate_questions(questions)


def test_classifier_response_mapping_access() -> None:
    answer = ChoiceAnswer(choice="urgent", probabilities={"urgent": 0.9, "normal": 0.1}, confidence=0.85)
    response = ClassifierResponse(
        answers={"priority": answer}, input_tokens=42, output_tokens=0, model="gemini-decision-2"
    )
    assert response["priority"] == answer
    assert response.get("priority") == answer
    assert response.get("missing") is None
    assert response.thought_tokens is None
    assert response.finish_reason is None
    with pytest.raises(KeyError):
        _ = response["missing"]


@pytest.mark.parametrize(
    ("gemini_env", "google_env", "api_key", "base_url", "expected_key", "expected_url"),
    [
        (
            "gem-token-placeholder",
            "goog-token-placeholder",
            None,
            None,
            "gem-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            None,
            "goog-token-placeholder",
            None,
            None,
            "goog-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "gem-token-placeholder",
            None,
            "explicit-token-placeholder",
            None,
            "explicit-token-placeholder",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "gem-token-placeholder",
            None,
            None,
            "https://proxy.example.test/",
            None,
            "https://proxy.example.test/v1beta/decisions",
        ),
    ],
)
def test_gemini_developer_config_and_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
    gemini_env: str | None,
    google_env: str | None,
    api_key: str | None,
    base_url: str | None,
    expected_key: str | None,
    expected_url: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    if gemini_env is not None:
        monkeypatch.setenv("GEMINI_API_KEY", gemini_env)
    if google_env is not None:
        monkeypatch.setenv("GOOGLE_API_KEY", google_env)

    classifier = GeminiDecisionsClassifier(api_key=api_key, base_url=base_url)
    assert isinstance(classifier, Classifier)
    assert classifier.api_key == expected_key
    assert classifier.url == expected_url


@pytest.mark.parametrize(
    ("location", "expected_base"),
    [
        ("global", "https://aiplatform.googleapis.com"),
        ("us", "https://aiplatform.us.rep.googleapis.com"),
        ("eu", "https://aiplatform.eu.rep.googleapis.com"),
        ("us-central1", "https://us-central1-aiplatform.googleapis.com"),
    ],
)
def test_gemini_vertex_endpoints_and_env_gating(
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    expected_base: str,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-env")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "europe-west4")

    classifier = GeminiDecisionsClassifier(vertexai=True, location=location)
    assert classifier.project == "proj-env"
    assert classifier.location == location
    assert classifier.base_url == expected_base
    assert classifier.url == f"{expected_base}/v1beta1/projects/proj-env/locations/{location}/decisions"


@pytest.mark.anyio
async def test_gemini_developer_classify_wire_and_decoding() -> None:
    captured: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(
            (
                str(request.url),
                dict(request.headers),
                decode_json(request.content),
            )
        )
        return _json_response(
            {
                "model": "gemini-decision-2",
                "answers": {
                    "route": {
                        "type": "choice",
                        "choice": "billing",
                        "probabilities": {"billing": 0.92, "support": 0.08},
                        "confidence": 0.9,
                    },
                    "urgent": {
                        "type": "noul",
                        "noul": 0.74,
                        "confidence": 0.8,
                    },
                    "severity": {
                        "type": "score",
                        "score": 1.4,
                        "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
                        "confidence": 0.7,
                    },
                    "pii": {
                        "refused": True,
                        "reason": "Insufficient context",
                    },
                },
                "usage_metadata": {
                    "prompt_token_count": 128,
                    "candidates_token_count": 0,
                },
            }
        )

    questions: dict[str, Question] = {
        "route": Choice(labels=("billing", "support"), instructions="Pick team", criteria={"billing": "Invoices"}),
        "urgent": Binary(instructions="Is it urgent?", threshold=0.75),
        "severity": Score(levels=("low", "medium", "high"), instructions="Rate severity"),
        "pii": Binary(instructions="Contains PII?"),
    }

    async with _mock_client(handler) as http_client:
        classifier = GeminiDecisionsClassifier(
            api_key="test-token-placeholder",
            client=http_client,
        )
        response = await classifier.classify("Invoice 42 failed", questions)

    assert len(captured) == 1
    req_url, req_headers, req_body = captured[0]
    assert req_url == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert req_headers["x-goog-api-key"] == "test-token-placeholder"
    assert req_body["model"] == "gemini-decision-2"
    assert req_body["input"] == "Invoice 42 failed"
    assert req_body["questions"]["urgent"] == {"type": "noul", "instructions": "Is it urgent?"}
    assert req_body["questions"]["route"] == {
        "type": "choice",
        "instructions": "Pick team",
        "criteria": {"billing": "Invoices", "support": ""},
    }
    assert req_body["questions"]["severity"] == {
        "type": "score",
        "criteria": ["low", "medium", "high"],
        "instructions": "Rate severity",
    }

    assert response["route"] == ChoiceAnswer(
        choice="billing",
        probabilities={"billing": 0.92, "support": 0.08},
        confidence=0.9,
    )
    assert response["urgent"] == BinaryAnswer(probability=0.74, passed=False, confidence=0.8)
    assert response["severity"] == ScoreAnswer(
        score=1.4,
        legend=("low", "medium", "high"),
        probabilities={"low": 0.1, "medium": 0.4, "high": 0.5},
        confidence=0.7,
    )
    pii_answer = response["pii"]
    assert isinstance(pii_answer, RefusalAnswer)
    assert pii_answer.reason == "Insufficient context"
    assert response.input_tokens == 128
    assert response.output_tokens == 0
    assert response.model == "gemini-decision-2"


@pytest.mark.parametrize(
    ("probability", "threshold", "expected_passed"),
    [
        (0.5, 0.5, True),
        (0.499, 0.5, False),
        (1.0, 0.99, True),
        (0.0, 0.0, True),
    ],
)
@pytest.mark.anyio
async def test_gemini_binary_threshold_boundaries(
    probability: float,
    threshold: float,
    expected_passed: bool,
) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return _json_response({"answers": {"check": {"type": "noul", "noul": probability}}})

    async with _mock_client(handler) as http_client:
        classifier = GeminiDecisionsClassifier(api_key="test-token-placeholder", client=http_client)
        response = await classifier.classify("sample", {"check": Binary(threshold=threshold)})

    assert response["check"] == BinaryAnswer(probability=probability, passed=expected_passed)


@pytest.mark.parametrize(
    "token_factory",
    [
        lambda: "test-token-placeholder",
        lambda: _async_token("test-token-placeholder"),
    ],
)
@pytest.mark.anyio
async def test_gemini_vertex_token_provider_authorization(token_factory: Callable[[], Any]) -> None:
    seen_auth: list[str] = []
    seen_urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(str(request.url))
        seen_auth.append(request.headers["authorization"])
        return _json_response({"answers": {"ok": {"type": "noul", "noul": 0.9}}})

    async with _mock_client(handler) as http_client:
        classifier = GeminiDecisionsClassifier(
            vertexai=True,
            project="my-project",
            location="us",
            token_provider=token_factory,
            client=http_client,
        )
        response = await classifier.classify("hello", {"ok": Binary()})

    assert seen_urls == ["https://aiplatform.us.rep.googleapis.com/v1beta1/projects/my-project/locations/us/decisions"]
    assert seen_auth == ["Bearer test-token-placeholder"]
    assert response["ok"] == BinaryAnswer(probability=0.9, passed=True)


async def _async_token(value: str) -> str:
    return value


@pytest.mark.anyio
async def test_gemini_vertex_adc_token_resolution_and_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_auth: list[str] = []

    class _FakeCredentials:
        valid = False
        token = "adc-token-placeholder"

        def refresh(self, request: Any) -> None:
            self.valid = True

    fake_google: Any = types.ModuleType("google")
    fake_auth: Any = types.ModuleType("google.auth")
    fake_transport: Any = types.ModuleType("google.auth.transport")
    fake_requests: Any = types.ModuleType("google.auth.transport.requests")

    def fake_default(scopes: list[str] | None = None) -> tuple[_FakeCredentials, str]:
        return _FakeCredentials(), "proj-1"

    class _FakeRequest:
        pass

    fake_auth.default = fake_default
    fake_requests.Request = _FakeRequest
    fake_google.auth = fake_auth
    fake_auth.transport = fake_transport
    fake_transport.requests = fake_requests

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.auth", fake_auth)
    monkeypatch.setitem(sys.modules, "google.auth.transport", fake_transport)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", fake_requests)

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        return _json_response({"answers": {"ok": {"probability": 0.8}}})

    classifier = GeminiDecisionsClassifier(vertexai=True, project="proj-1", location="eu")
    classifier._transport = ProviderTransport(client=_mock_client(handler))
    classifier._client_supplies_auth = False
    headers = await classifier._auth_headers()
    assert headers == {"Authorization": "Bearer adc-token-placeholder"}
    await classifier._transport.aclose()

    real_import = builtins.__import__

    def deny_google_auth(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "google.auth" or name.startswith("google.auth."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_google_auth)
    no_auth_classifier = GeminiDecisionsClassifier(vertexai=True, project="proj-1")
    with pytest.raises(MissingDependencyError, match="google-auth"):
        await no_auth_classifier.classify("hello", {"ok": Binary()})


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"api_key": None}, "API key"),
        ({"vertexai": True, "project": None}, "project"),
    ],
)
@pytest.mark.anyio
async def test_gemini_missing_credentials_or_project_raises_before_http(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    pattern: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    classifier = GeminiDecisionsClassifier(**kwargs)
    with pytest.raises(ValueError, match=pattern):
        await classifier.classify("content", {"q": Binary()})


@pytest.mark.parametrize(
    ("method", "status_code", "body", "exc_type"),
    [
        ("post", 429, b'{"error":"rate_limited"}', ProviderHTTPError),
        ("post", 500, b"server error", ProviderHTTPError),
        ("get", 500, b"server error", ProviderHTTPError),
        ("post", 200, b"{bad json", ProviderStreamError),
        ("post", 200, b'["not-an-object"]', ProviderStreamError),
        ("get", 200, b"not-json", ProviderStreamError),
    ],
)
@pytest.mark.anyio
async def test_provider_transport_json_errors(
    method: str,
    status_code: int,
    body: bytes,
    exc_type: type[Exception],
) -> None:
    async with _mock_client(lambda _: httpx2.Response(status_code, content=body)) as http_client:
        transport = ProviderTransport(client=http_client)
        with pytest.raises(exc_type):
            if method == "post":
                await transport.post_json("https://example.test/api", headers={}, payload={"x": 1})
            else:
                await transport.get_json("https://example.test/api", headers={})


@pytest.mark.anyio
async def test_provider_transport_get_json_and_client_ownership() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(dict(request.headers))
        return _json_response({"status": "ok"})

    injected = _mock_client(handler)
    transport = ProviderTransport(client=injected)
    data = await transport.get_json("https://example.test/health", headers={"X-Test": "1"})
    assert data == {"status": "ok"}
    assert seen_headers[0]["accept"] == "application/json"
    assert seen_headers[0]["x-test"] == "1"
    await transport.aclose()
    assert not injected.is_closed
    await injected.aclose()

    owned = GeminiDecisionsClassifier(api_key="test-token-placeholder")
    owned_client = owned._transport._ensure_client()
    assert not owned_client.is_closed
    async with owned:
        pass
    assert owned_client.is_closed


@pytest.mark.parametrize(
    ("status_code", "body", "exc_type"),
    [
        (429, b"{}", ProviderHTTPError),
        (500, b"{}", ProviderHTTPError),
        (200, b"{not-json", ProviderStreamError),
        (200, b'{"model":"gemini-decision-2"}', ProviderStreamError),
    ],
)
@pytest.mark.anyio
async def test_gemini_http_and_decode_errors(
    status_code: int,
    body: bytes,
    exc_type: type[Exception],
) -> None:
    async with _mock_client(lambda _: httpx2.Response(status_code, content=body)) as http_client:
        classifier = GeminiDecisionsClassifier(api_key="test-token-placeholder", client=http_client)
        with pytest.raises(exc_type):
            await classifier.classify("content", {"q": Binary()})


@pytest.mark.anyio
async def test_gemini_aclose_preserves_injected_client_and_validates_before_http() -> None:
    calls = 0

    def handler(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return _json_response({"answers": {}})

    injected = _mock_client(handler)
    classifier = GeminiDecisionsClassifier(api_key="test-token-placeholder", client=injected)
    with pytest.raises(ValueError, match="between 1 and 1000"):
        await classifier.classify("content", {})
    assert calls == 0

    async with classifier:
        pass
    assert not injected.is_closed
    await injected.aclose()


@pytest.mark.parametrize(
    ("classifier_cls", "env_var", "default_base", "endpoint_path", "default_model"),
    [
        (
            OpenAIDecisionsClassifier,
            "OPENAI_API_KEY",
            "https://api.openai.com/v1",
            "/decisions",
            "gpt-6-luna",
        ),
        (
            TypesafeDecisionsClassifier,
            "TYPESAFE_API_KEY",
            "https://api.typesafe.ai/v1",
            "/systemone",
            "jev-latest",
        ),
    ],
)
@pytest.mark.parametrize(
    ("env_value", "api_key", "base_url", "use_client", "expected_key", "expected_suffix"),
    [
        ("env-token-placeholder", None, None, False, "env-token-placeholder", ""),
        ("env-token-placeholder", "explicit-token-placeholder", None, False, "explicit-token-placeholder", ""),
        ("env-token-placeholder", None, "https://proxy.example.test/v1/", False, None, ""),
        ("env-token-placeholder", None, None, True, None, ""),
    ],
)
@pytest.mark.anyio
async def test_bearer_decisions_classifier_config_and_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
    classifier_cls: type[OpenAIDecisionsClassifier] | type[TypesafeDecisionsClassifier],
    env_var: str,
    default_base: str,
    endpoint_path: str,
    default_model: str,
    env_value: str,
    api_key: str | None,
    base_url: str | None,
    use_client: bool,
    expected_key: str | None,
    expected_suffix: str,
) -> None:
    monkeypatch.setenv(env_var, env_value)
    kwargs: dict[str, Any] = {}
    if api_key is not None:
        kwargs["api_key"] = api_key
    if base_url is not None:
        kwargs["base_url"] = base_url
        expected_base = base_url.rstrip("/")
    else:
        expected_base = default_base

    client = _mock_client(lambda _: _json_response({"answers": {}})) if use_client else None
    if client is not None:
        kwargs["client"] = client

    try:
        classifier = classifier_cls(**kwargs)
        assert isinstance(classifier, Classifier)
        assert classifier.model == default_model
        assert classifier.api_key == expected_key
        assert classifier.url == f"{expected_base}{endpoint_path}{expected_suffix}"
    finally:
        if client is not None:
            await client.aclose()


@pytest.mark.parametrize(
    ("classifier_cls", "expected_url", "expected_model"),
    [
        (OpenAIDecisionsClassifier, "https://api.openai.com/v1/decisions", "gpt-6-luna"),
        (TypesafeDecisionsClassifier, "https://api.typesafe.ai/v1/systemone", "jev-latest"),
    ],
)
@pytest.mark.parametrize(
    ("usage_payload", "expected_input", "expected_output"),
    [
        ({"input_tokens": 96, "output_tokens": 4}, 96, 4),
        ({"prompt_tokens": 64, "completion_tokens": 0}, 64, 0),
    ],
)
@pytest.mark.parametrize(
    ("explicit_key", "expect_auth_header"),
    [
        ("test-token-placeholder", True),
        (None, False),
    ],
)
@pytest.mark.anyio
async def test_bearer_decisions_classifier_wire_and_decoding(
    monkeypatch: pytest.MonkeyPatch,
    classifier_cls: type[OpenAIDecisionsClassifier] | type[TypesafeDecisionsClassifier],
    expected_url: str,
    expected_model: str,
    usage_payload: dict[str, int],
    expected_input: int,
    expected_output: int,
    explicit_key: str | None,
    expect_auth_header: bool,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    captured: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append((str(request.url), dict(request.headers), decode_json(request.content)))
        answers: Any
        if classifier_cls is OpenAIDecisionsClassifier:
            answers = [
                {"name": "urgent", "type": "predicate", "probability": 0.75, "confidence": 0.82},
                {
                    "name": "route",
                    "type": "choice",
                    "choice": "support",
                    "confidence": 0.88,
                    "probabilities": [
                        {"value": "support", "probability": 0.8},
                        {"value": "billing", "probability": 0.2},
                    ],
                },
                {
                    "name": "severity",
                    "type": "score",
                    "score": 0.5,
                    "confidence": 0.7,
                    "probabilities": [{"value": 1, "probability": 0.5}, {"value": 0, "probability": 0.5}],
                },
                {"name": "pii", "type": "refusal", "reason": "Redacted policy"},
            ]
        else:
            answers = {
                "route": {
                    "type": "choice",
                    "choice": "support",
                    "probabilities": {"billing": 0.2, "support": 0.8},
                    "confidence": 0.88,
                },
                "urgent": {"type": "noul", "noul": 0.75, "confidence": 0.82},
                "severity": {"type": "score", "score": 0.5, "probabilities": {"0": 0.5, "1": 0.5}, "confidence": 0.7},
                "pii": {"refused": True, "reason": "Redacted policy"},
            }
        return _json_response({"model": expected_model, "answers": answers, "usage": usage_payload})

    questions: dict[str, Question] = {
        "route": Choice(labels=("billing", "support"), instructions="Route ticket", criteria={"billing": "Invoices"}),
        "urgent": Binary(instructions="Is it urgent?", threshold=0.75),
        "severity": Score(levels=("low", "high"), instructions="Rate severity"),
        "pii": Binary(instructions="Contains PII?"),
    }

    async with _mock_client(handler) as http_client:
        classifier = classifier_cls(api_key=explicit_key, client=http_client)
        response = await classifier.classify("Need help with account", questions)

    assert len(captured) == 1
    req_url, req_headers, req_body = captured[0]
    assert req_url == expected_url
    if expect_auth_header:
        assert req_headers["authorization"] == f"Bearer {explicit_key}"
    else:
        assert "authorization" not in req_headers
    assert req_body["model"] == expected_model
    if classifier_cls is OpenAIDecisionsClassifier:
        assert req_body["input"] == "Need help with account"
        assert req_body["questions"] == [
            {
                "name": "route",
                "type": "choice",
                "instructions": "Route ticket",
                "choices": [{"value": "billing", "description": "Invoices"}, {"value": "support"}],
            },
            {"name": "urgent", "type": "predicate", "instructions": "Is it urgent?"},
            {
                "name": "severity",
                "type": "score",
                "instructions": "Rate severity",
                "levels": [{"label": "0", "description": "low"}, {"label": "1", "description": "high"}],
            },
            {"name": "pii", "type": "predicate", "instructions": "Contains PII?"},
        ]
    else:
        assert "input" not in req_body
        assert req_body["state"] == "Need help with account"
        assert req_body["questions"] == {
            "route": {
                "type": "choice",
                "instructions": "Route ticket",
                "criteria": {"billing": "Invoices", "support": None},
            },
            "urgent": {"type": "noul", "instructions": "Is it urgent?"},
            "severity": {"type": "score", "instructions": "Rate severity", "criteria": ["low", "high"]},
            "pii": {"type": "noul", "instructions": "Contains PII?"},
        }

    assert response["route"] == ChoiceAnswer(
        choice="support",
        probabilities={"billing": 0.2, "support": 0.8},
        confidence=0.88,
    )
    assert response["urgent"] == BinaryAnswer(probability=0.75, passed=True, confidence=0.82)
    assert response["severity"] == ScoreAnswer(
        score=0.5,
        legend=("low", "high"),
        probabilities={"low": 0.5, "high": 0.5},
        confidence=0.7,
    )
    pii_answer = response["pii"]
    assert isinstance(pii_answer, RefusalAnswer)
    assert pii_answer.reason == "Redacted policy"
    assert response.input_tokens == expected_input
    assert response.output_tokens == expected_output
    assert response.thought_tokens is None
    assert response.finish_reason is None
    assert response.model == expected_model
    assert response.raw_usage == usage_payload


@pytest.mark.parametrize(
    ("classifier_cls", "env_var"),
    [
        (OpenAIDecisionsClassifier, "OPENAI_API_KEY"),
        (TypesafeDecisionsClassifier, "TYPESAFE_API_KEY"),
    ],
)
@pytest.mark.anyio
async def test_bearer_decisions_classifier_missing_api_key_raises_before_http(
    monkeypatch: pytest.MonkeyPatch,
    classifier_cls: type[OpenAIDecisionsClassifier] | type[TypesafeDecisionsClassifier],
    env_var: str,
) -> None:
    monkeypatch.delenv(env_var, raising=False)
    classifier = classifier_cls()
    with pytest.raises(ValueError, match="API key"):
        await classifier.classify("content", {"q": Binary()})


@pytest.mark.parametrize(
    "classifier_cls",
    [OpenAIDecisionsClassifier, TypesafeDecisionsClassifier],
)
@pytest.mark.parametrize(
    ("status_code", "body", "exc_type"),
    [
        (503, b'{"error":"unavailable"}', ProviderHTTPError),
        (200, b"{not-json", ProviderStreamError),
        (200, b'{"model":"test-model"}', ProviderStreamError),
    ],
)
@pytest.mark.anyio
async def test_bearer_decisions_classifier_http_and_decode_errors(
    classifier_cls: type[OpenAIDecisionsClassifier] | type[TypesafeDecisionsClassifier],
    status_code: int,
    body: bytes,
    exc_type: type[Exception],
) -> None:
    async with _mock_client(lambda _: httpx2.Response(status_code, content=body)) as http_client:
        classifier = classifier_cls(api_key="test-token-placeholder", client=http_client)
        with pytest.raises(exc_type):
            await classifier.classify("content", {"q": Binary()})


@pytest.mark.parametrize(
    "classifier_cls",
    [OpenAIDecisionsClassifier, TypesafeDecisionsClassifier],
)
@pytest.mark.anyio
async def test_bearer_decisions_classifier_context_manager_lifecycle(
    classifier_cls: type[OpenAIDecisionsClassifier] | type[TypesafeDecisionsClassifier],
) -> None:
    owned = classifier_cls(api_key="test-token-placeholder")
    owned_client = owned._transport._ensure_client()
    closed_before = owned_client.is_closed
    assert not closed_before
    async with owned:
        pass
    assert owned_client.is_closed

    injected = _mock_client(lambda _: _json_response({"answers": {"q": {"probability": 0.9}}}))
    borrowed = classifier_cls(api_key="test-token-placeholder", client=injected)
    async with borrowed:
        pass
    assert not injected.is_closed
    await injected.aclose()


@contextlib.contextmanager
def _isolated_classifiers_package() -> Iterator[Any]:
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if mod.startswith("litestar_mcp.agent.classifiers")
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)
    try:
        pkg = importlib.import_module("litestar_mcp.agent.classifiers")
        yield pkg
    finally:
        for mod in list(sys.modules.keys()):
            if mod.startswith("litestar_mcp.agent.classifiers"):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    ("chunks", "expected_input", "expected_output", "expected_model"),
    [
        (
            [
                '{"route":{"choice":"billing","probabilities":{"billing":0.95,"support":0.05},"confidence":0.9},',
                '"urgent":{"probability":0.75,"confidence":0.8},',
                '"severity":{"score":0.9,"probabilities":{"low":0.1,"high":0.9},"confidence":0.85},',
                '"pii":{"refused":true,"reason":"Redacted"}}',
            ],
            110,
            24,
            "mock-llm-v1",
        ),
        (
            [
                "```json\n",
                '{"answers":{"route":{"choice":"billing","probabilities":{"billing":0.95,"support":0.05},"confidence":0.9},',
                '"urgent":{"probability":0.75,"confidence":0.8},',
                '"severity":{"score":0.9,"probabilities":{"low":0.1,"high":0.9},"confidence":0.85},',
                '"pii":{"refused":true,"reason":"Redacted"}}}',
                "\n```",
            ],
            88,
            19,
            None,
        ),
        (
            [
                "```\n",
                '{"route":{"choice":"billing","probabilities":{"billing":0.95,"support":0.05},"confidence":0.9},',
                '"urgent":{"probability":0.75,"confidence":0.8},',
                '"severity":{"score":0.9,"probabilities":{"low":0.1,"high":0.9},"confidence":0.85},',
                '"pii":{"refused":true,"reason":"Redacted"}}',
                "\n```",
            ],
            None,
            0,
            None,
        ),
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_decodes_json_and_usage(
    chunks: list[str],
    expected_input: int | None,
    expected_output: int,
    expected_model: str | None,
) -> None:
    deltas = [ModelDelta(event_type="delta", text=chunk) for chunk in chunks]
    if expected_input is not None or expected_output > 0 or expected_model is not None:
        deltas.append(
            ModelDelta(
                event_type="usage",
                prompt_tokens=expected_input,
                completion_tokens=expected_output,
                response_model=expected_model,
            )
        )
    mock = MockModelClient(responses=[deltas])
    options = GenerationOptions(temperature=0.0, max_tokens=256)
    classifier = LlmClassifier(mock, system_instruction="Be concise.", options=options)
    assert isinstance(classifier, Classifier)

    questions: dict[str, Question] = {
        "route": Choice(labels=("billing", "support"), instructions="Pick team"),
        "urgent": Binary(instructions="Is it urgent?", threshold=0.75),
        "severity": Score(levels=("low", "high"), instructions="Rate severity"),
        "pii": Binary(instructions="Contains PII?"),
    }
    response = await classifier.classify("Invoice 42 failed", questions)

    assert len(mock.call_history) == 1
    call = mock.call_history[0]
    assert call["options"] == options
    assert call["tools"] == []
    assert len(call["messages"]) == 1
    assert call["messages"][0].role == "user"
    assert call["messages"][0].content == "Invoice 42 failed"
    system_prompt = call["system_instruction"]
    assert system_prompt is not None
    assert "Be concise." in system_prompt
    assert '"route"' in system_prompt
    assert '"choice"' in system_prompt
    assert '"binary"' in system_prompt
    assert '"score"' in system_prompt
    assert '"billing"' in system_prompt
    assert '"low"' in system_prompt

    assert response["route"] == ChoiceAnswer(
        choice="billing",
        probabilities={"billing": 0.95, "support": 0.05},
        confidence=0.9,
    )
    assert response["urgent"] == BinaryAnswer(probability=0.75, passed=True, confidence=0.8)
    assert response["severity"] == ScoreAnswer(
        score=0.9,
        legend=("low", "high"),
        probabilities={"low": 0.1, "high": 0.9},
        confidence=0.85,
    )
    pii_answer = response["pii"]
    assert isinstance(pii_answer, RefusalAnswer)
    assert pii_answer.reason == "Redacted"
    assert response.input_tokens == expected_input
    assert response.output_tokens == expected_output
    assert response.thought_tokens is None
    assert response.finish_reason is None
    assert response.model == expected_model
    if expected_input is not None:
        assert response.raw_usage == {"completion_tokens": expected_output, "prompt_tokens": expected_input}
    else:
        assert response.raw_usage is None


@pytest.mark.parametrize(
    ("payload_json", "expected_reason"),
    [
        ('{"route":{"choice":"unknown"}}', "Missing or invalid choice label"),
        ('{"urgent":{"probability":0.8}}', "Missing answer for question"),
        ('{"route":"bad-shape"}', "Invalid answer payload"),
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_invalid_or_missing_entry_falls_back_to_refusal(
    payload_json: str,
    expected_reason: str,
) -> None:
    mock = MockModelClient(responses=[[ModelDelta(event_type="delta", text=payload_json)]])
    classifier = LlmClassifier(mock)
    questions: dict[str, Question] = {
        "route": Choice(labels=("billing", "support")),
        "urgent": Binary(threshold=0.5),
    }
    response = await classifier.classify("Need billing help", questions)

    route_answer = response["route"]
    assert isinstance(route_answer, RefusalAnswer)
    assert expected_reason in route_answer.reason


@pytest.mark.anyio
async def test_llm_classifier_preserves_three_kwarg_model_client() -> None:
    class _ThreeKwargClient:
        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[Any],
            tools: Sequence[Any],
        ) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(event_type="delta", text='{"ok":{"probability":0.2}}')

    classifier = LlmClassifier(_ThreeKwargClient(), options=GenerationOptions(temperature=0.0))
    response = await classifier.classify("hello", {"ok": Binary(threshold=0.5)})
    assert response["ok"] == BinaryAnswer(probability=0.2, passed=False)


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "not json at all",
        "```json\n{bad json\n```",
        '["not", "an", "object"]',
        "42",
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_malformed_output_raises_provider_stream_error(bad_text: str) -> None:
    mock = MockModelClient(responses=[[ModelDelta(event_type="delta", text=bad_text)]])
    classifier = LlmClassifier(mock)
    with pytest.raises(ProviderStreamError):
        await classifier.classify("sample", {"ok": Binary()})


@pytest.mark.parametrize(
    ("usage_deltas", "expected_input", "expected_output", "expected_thought", "expected_finish", "expected_raw"),
    [
        (
            [
                ModelDelta(
                    event_type="usage",
                    prompt_tokens=40,
                    completion_tokens=12,
                    thought_tokens=64,
                    finish_reason="STOP",
                )
            ],
            40,
            12,
            64,
            "STOP",
            {"completion_tokens": 12, "prompt_tokens": 40, "thought_tokens": 64},
        ),
        (
            [
                ModelDelta(
                    event_type="usage",
                    prompt_tokens=40,
                    completion_tokens=12,
                    thought_tokens=0,
                    finish_reason="STOP",
                )
            ],
            40,
            12,
            0,
            "STOP",
            {"completion_tokens": 12, "prompt_tokens": 40, "thought_tokens": 0},
        ),
        (
            [
                ModelDelta(
                    event_type="usage",
                    prompt_tokens=40,
                    completion_tokens=12,
                    thought_tokens=None,
                    finish_reason="STOP",
                )
            ],
            40,
            12,
            None,
            "STOP",
            {"completion_tokens": 12, "prompt_tokens": 40},
        ),
        (
            [
                ModelDelta(
                    event_type="usage",
                    prompt_tokens=20,
                    completion_tokens=5,
                    thought_tokens=15,
                    finish_reason="end_turn",
                ),
                ModelDelta(
                    event_type="usage",
                    prompt_tokens=10,
                    completion_tokens=7,
                    thought_tokens=25,
                    finish_reason="STOP",
                ),
                ModelDelta(event_type="usage", finish_reason=None),
                ModelDelta(event_type="usage", finish_reason=""),
            ],
            30,
            12,
            40,
            "STOP",
            {"completion_tokens": 12, "prompt_tokens": 30, "thought_tokens": 40},
        ),
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_propagates_thought_tokens_and_finish_reason(
    usage_deltas: list[ModelDelta],
    expected_input: int | None,
    expected_output: int,
    expected_thought: int | None,
    expected_finish: str | None,
    expected_raw: dict[str, Any],
) -> None:
    deltas = [
        ModelDelta(event_type="thought", text="not json reasoning", thought="not json reasoning"),
        ModelDelta(event_type="delta", text='{"ok":{"probability":0.9}}'),
        *usage_deltas,
    ]
    classifier = LlmClassifier(MockModelClient(responses=[deltas]))
    response = await classifier.classify("sample", {"ok": Binary()})

    assert response["ok"] == BinaryAnswer(probability=0.9, passed=True)
    assert response.input_tokens == expected_input
    assert response.output_tokens == expected_output
    assert response.thought_tokens == expected_thought
    assert response.finish_reason == expected_finish
    assert response.raw_usage == expected_raw


@pytest.mark.parametrize(
    ("text", "finish_reason", "completion_tokens", "thought_tokens", "max_tokens", "expected_message"),
    [
        (
            "",
            "MAX_TOKENS",
            0,
            256,
            256,
            "LlmClassifier response was truncated (finish_reason=MAX_TOKENS, output_tokens=0, thought_tokens=256, max_tokens=256)",
        ),
        (
            '{"ok":{"prob',
            "MAX_TOKENS",
            12,
            244,
            256,
            "LlmClassifier response was truncated (finish_reason=MAX_TOKENS, output_tokens=12, thought_tokens=244, max_tokens=256)",
        ),
        (
            '{"ok":{"probability":0.9}}',
            "MAX_TOKENS",
            16,
            0,
            None,
            "LlmClassifier response was truncated (finish_reason=MAX_TOKENS, output_tokens=16, thought_tokens=0)",
        ),
        (
            '{"ok":',
            "max_tokens",
            64,
            None,
            64,
            "LlmClassifier response was truncated (finish_reason=max_tokens, output_tokens=64, max_tokens=64)",
        ),
        (
            '{"ok":',
            "length",
            32,
            None,
            None,
            "LlmClassifier response was truncated (finish_reason=length, output_tokens=32)",
        ),
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_truncation_raises_provider_stream_error(
    text: str,
    finish_reason: str,
    completion_tokens: int,
    thought_tokens: int | None,
    max_tokens: int | None,
    expected_message: str,
) -> None:
    deltas = [
        ModelDelta(event_type="delta", text=text),
        ModelDelta(
            event_type="usage",
            prompt_tokens=50,
            completion_tokens=completion_tokens,
            thought_tokens=thought_tokens,
            finish_reason=finish_reason,
        ),
    ]
    options = GenerationOptions(max_tokens=max_tokens) if max_tokens is not None else None
    classifier = LlmClassifier(MockModelClient(responses=[deltas]), options=options)

    with pytest.raises(ProviderStreamError) as exc_info:
        await classifier.classify("sample", {"ok": Binary()})

    assert str(exc_info.value) == expected_message
    assert exc_info.value.finish_reason == finish_reason
    assert "invalid JSON" not in str(exc_info.value)


@pytest.mark.anyio
async def test_llm_classifier_truncation_from_provider_error_without_usage_delta() -> None:
    upstream_error = ProviderStreamError("upstream failed", finish_reason="MAX_TOKENS")

    class _FailingClient:
        async def stream_turn(
            self,
            *,
            system_instruction: str | None,
            messages: Sequence[Any],
            tools: Sequence[Any],
        ) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(event_type="delta", text='{"ok":')
            raise upstream_error

    classifier = LlmClassifier(_FailingClient(), options=GenerationOptions(max_tokens=64))
    with pytest.raises(ProviderStreamError) as exc_info:
        await classifier.classify("sample", {"ok": Binary()})

    assert str(exc_info.value) == "LlmClassifier response was truncated (finish_reason=MAX_TOKENS, max_tokens=64)"
    assert exc_info.value.finish_reason == "MAX_TOKENS"
    assert exc_info.value.__cause__ is upstream_error


@pytest.mark.anyio
async def test_llm_classifier_malformed_output_with_stop_finish_reason() -> None:
    mock = MockModelClient(
        responses=[
            [
                ModelDelta(event_type="delta", text="{bad"),
                ModelDelta(event_type="usage", prompt_tokens=10, completion_tokens=2, finish_reason="STOP"),
            ]
        ]
    )
    classifier = LlmClassifier(mock)
    with pytest.raises(ProviderStreamError, match="LlmClassifier model returned invalid JSON") as exc_info:
        await classifier.classify("sample", {"ok": Binary()})

    assert exc_info.value.finish_reason is None


def _google_payload_response(payload: dict[str, Any], *, stream: bool) -> httpx2.Response:
    if stream:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: " + encode_json(payload) + b"\n\n",
        )
    return _json_response(payload)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("candidate", "usage_metadata", "expected_output", "expected_thought"),
    [
        (
            {"content": {"role": "model", "parts": [{"text": '{"ok":{"prob'}]}, "finishReason": "MAX_TOKENS"},
            {"promptTokenCount": 80, "candidatesTokenCount": 12, "thoughtsTokenCount": 244},
            12,
            244,
        ),
        (
            {"finishReason": "MAX_TOKENS"},
            {"promptTokenCount": 80, "thoughtsTokenCount": 256},
            0,
            256,
        ),
    ],
)
@pytest.mark.anyio
async def test_llm_classifier_google_provider_max_tokens_truncation(
    stream: bool,
    candidate: dict[str, Any],
    usage_metadata: dict[str, int],
    expected_output: int,
    expected_thought: int,
) -> None:
    payload = {"modelVersion": "gemini-4-hydrogen", "candidates": [candidate], "usageMetadata": usage_metadata}
    async with _mock_client(lambda _: _google_payload_response(payload, stream=stream)) as client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=client)
        options = GenerationOptions(max_tokens=256, thinking_level="MEDIUM", stream=stream)
        classifier = LlmClassifier(provider, options=options)
        with pytest.raises(ProviderStreamError) as exc_info:
            await classifier.classify("sample", {"ok": Binary()})

    expected = (
        f"LlmClassifier response was truncated (finish_reason=MAX_TOKENS, "
        f"output_tokens={expected_output}, thought_tokens={expected_thought}, max_tokens=256)"
    )
    assert str(exc_info.value) == expected
    assert exc_info.value.finish_reason == "MAX_TOKENS"
    assert isinstance(exc_info.value.__cause__, ProviderStreamError)
    assert exc_info.value.__cause__.finish_reason == "MAX_TOKENS"
    assert "invalid JSON" not in str(exc_info.value)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.anyio
async def test_llm_classifier_google_provider_stop_propagates_thought_tokens(stream: bool) -> None:
    payload = {
        "modelVersion": "gemini-4-hydrogen",
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "Checking condition"},
                        {"text": '{"ok":{"probability":0.85}}'},
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 11, "thoughtsTokenCount": 42},
    }
    async with _mock_client(lambda _: _google_payload_response(payload, stream=stream)) as client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=client)
        classifier = LlmClassifier(provider, options=GenerationOptions(stream=stream, include_thoughts=True))
        response = await classifier.classify("sample", {"ok": Binary()})

    assert response["ok"] == BinaryAnswer(probability=0.85, passed=True)
    assert response.input_tokens == 90
    assert response.output_tokens == 11
    assert response.thought_tokens == 42
    assert response.finish_reason == "STOP"
    assert response.model == "gemini-4-hydrogen"
    assert response.raw_usage == {"completion_tokens": 11, "prompt_tokens": 90, "thought_tokens": 42}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.anyio
async def test_llm_classifier_google_provider_safety_error_passes_through(stream: bool) -> None:
    payload = {
        "candidates": [{"content": {"role": "model", "parts": [{"text": "blocked"}]}, "finishReason": "SAFETY"}],
        "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 1},
    }
    async with _mock_client(lambda _: _google_payload_response(payload, stream=stream)) as client:
        provider = GoogleProvider(api_key="test-token-placeholder", client=client)
        classifier = LlmClassifier(provider, options=GenerationOptions(stream=stream))
        with pytest.raises(ProviderStreamError) as exc_info:
            await classifier.classify("sample", {"ok": Binary()})

    message = str(exc_info.value)
    assert "did not complete" in message
    assert "finish_reason=SAFETY" in message
    assert "truncated" not in message
    assert exc_info.value.finish_reason == "SAFETY"
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize(
    ("symbol", "expected_submodule", "unloaded_siblings"),
    [
        (
            "Binary",
            "litestar_mcp.agent.classifiers._types",
            (
                "litestar_mcp.agent.classifiers.gemini",
                "litestar_mcp.agent.classifiers.openai",
                "litestar_mcp.agent.classifiers.typesafe",
                "litestar_mcp.agent.classifiers.llm",
            ),
        ),
        (
            "BinaryAnswer",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.llm",),
        ),
        (
            "Choice",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.gemini",),
        ),
        (
            "ChoiceAnswer",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.openai",),
        ),
        (
            "Classifier",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.typesafe",),
        ),
        (
            "ClassifierResponse",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.llm",),
        ),
        (
            "RefusalAnswer",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.gemini",),
        ),
        (
            "Score",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.openai",),
        ),
        (
            "ScoreAnswer",
            "litestar_mcp.agent.classifiers._types",
            ("litestar_mcp.agent.classifiers.typesafe",),
        ),
        (
            "GeminiDecisionsClassifier",
            "litestar_mcp.agent.classifiers.gemini",
            (
                "litestar_mcp.agent.classifiers.openai",
                "litestar_mcp.agent.classifiers.typesafe",
                "litestar_mcp.agent.classifiers.llm",
            ),
        ),
        (
            "OpenAIDecisionsClassifier",
            "litestar_mcp.agent.classifiers.openai",
            (
                "litestar_mcp.agent.classifiers.gemini",
                "litestar_mcp.agent.classifiers.typesafe",
                "litestar_mcp.agent.classifiers.llm",
            ),
        ),
        (
            "TypesafeDecisionsClassifier",
            "litestar_mcp.agent.classifiers.typesafe",
            (
                "litestar_mcp.agent.classifiers.gemini",
                "litestar_mcp.agent.classifiers.openai",
                "litestar_mcp.agent.classifiers.llm",
            ),
        ),
        (
            "LlmClassifier",
            "litestar_mcp.agent.classifiers.llm",
            (
                "litestar_mcp.agent.classifiers.gemini",
                "litestar_mcp.agent.classifiers.openai",
                "litestar_mcp.agent.classifiers.typesafe",
            ),
        ),
    ],
)
def test_classifiers_package_lazy_exports(
    symbol: str,
    expected_submodule: str,
    unloaded_siblings: tuple[str, ...],
) -> None:
    with _isolated_classifiers_package() as classifiers_pkg:
        assert "litestar_mcp.agent.classifiers.gemini" not in sys.modules
        assert "litestar_mcp.agent.classifiers.openai" not in sys.modules
        assert "litestar_mcp.agent.classifiers.typesafe" not in sys.modules
        assert "litestar_mcp.agent.classifiers.llm" not in sys.modules
        assert len(classifiers_pkg.__all__) == 13
        assert symbol in classifiers_pkg.__all__
        assert symbol in dir(classifiers_pkg)

        resolved = getattr(classifiers_pkg, symbol)
        assert resolved is not None
        assert expected_submodule in sys.modules
        assert all(sibling not in sys.modules for sibling in unloaded_siblings)


def test_classifiers_package_unknown_attribute_raises() -> None:
    with (
        _isolated_classifiers_package() as classifiers_pkg,
        pytest.raises(
            AttributeError,
            match=r"module 'litestar_mcp\.agent\.classifiers' has no attribute 'MissingClassifier'",
        ),
    ):
        _ = classifiers_pkg.MissingClassifier


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (0.5, 0.5),
        (-1e-7, 0.0),
        (1.0000001, 1.0),
        (1, 1.0),
        (0, 0.0),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (True, None),
        (False, None),
        ("0.5", None),
        (None, None),
    ],
)
def test_extract_float_rejects_non_finite_and_non_numeric(raw_value: Any, expected: float | None) -> None:
    assert _extract_float(raw_value) == expected


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_decode_answer_rejects_non_finite_floats(non_finite: float) -> None:
    binary_refusal = _decode_answer({"probability": non_finite, "confidence": non_finite}, Binary())
    assert isinstance(binary_refusal, RefusalAnswer)
    assert binary_refusal.reason == "Missing or invalid binary probability"

    score_refusal = _decode_answer({"score": non_finite}, Score(levels=("low", "high")))
    assert isinstance(score_refusal, RefusalAnswer)
    assert score_refusal.reason == "Missing or invalid rubric score"

    choice_answer = _decode_answer(
        {
            "choice": "a",
            "confidence": non_finite,
            "probabilities": {"a": 0.9, "b": non_finite},
        },
        Choice(labels=("a", "b")),
    )
    assert choice_answer == ChoiceAnswer(choice="a", probabilities={"a": 0.9}, confidence=None)


@pytest.mark.parametrize(
    "classifier_cls",
    [GeminiDecisionsClassifier, OpenAIDecisionsClassifier, TypesafeDecisionsClassifier],
)
@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf"), 1.01, -0.1, True, "1", None])
@pytest.mark.anyio
async def test_decisions_classifiers_reject_invalid_numbers(
    classifier_cls: type[GeminiDecisionsClassifier]
    | type[OpenAIDecisionsClassifier]
    | type[TypesafeDecisionsClassifier],
    invalid: Any,
) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        if classifier_cls is OpenAIDecisionsClassifier:
            return _json_response(
                {
                    "answers": [
                        {"name": "flag", "type": "predicate", "probability": invalid},
                        {
                            "name": "rubric",
                            "type": "score",
                            "score": invalid,
                            "probabilities": [{"value": 0, "probability": 1}, {"value": 1, "probability": 0}],
                        },
                        {
                            "name": "route",
                            "type": "choice",
                            "choice": "yes",
                            "probabilities": [
                                {"value": "yes", "probability": invalid},
                                {"value": "no", "probability": 0},
                            ],
                        },
                    ]
                }
            )
        return _json_response(
            {
                "answers": {
                    "flag": {"type": "noul", "noul": invalid},
                    "rubric": {"type": "score", "score": invalid, "probabilities": {"0": 1, "1": 0}},
                    "route": {"type": "choice", "choice": "yes", "probabilities": {"yes": invalid, "no": 0}},
                }
            }
        )

    async with _mock_client(handler) as client:
        response = await classifier_cls(client=client).classify(
            "sample",
            {
                "flag": Binary(),
                "rubric": Score(levels=("low", "high")),
                "route": Choice(labels=("yes", "no")),
            },
        )
    assert isinstance(response["flag"], RefusalAnswer)
    assert isinstance(response["rubric"], RefusalAnswer)
    assert isinstance(response["route"], RefusalAnswer)


@pytest.mark.parametrize("answers", [{}, [None], [{"name": "other"}], [{"name": "q"}, {"name": "q"}]])
@pytest.mark.anyio
async def test_openai_invalid_answer_names(answers: Any) -> None:
    async with _mock_client(lambda _: _json_response({"answers": answers})) as client:
        with pytest.raises(ProviderStreamError, match="answer"):
            await OpenAIDecisionsClassifier(client=client).classify("sample", {"q": Binary()})


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "predicate", "probability": 0.5},
        {"type": "score", "score": 0.5, "probabilities": {}},
        {
            "type": "score",
            "score": 0.5,
            "probabilities": [{"value": False, "probability": 0.5}, {"value": 1, "probability": 0.5}],
        },
        {
            "type": "score",
            "score": 0.5,
            "probabilities": [{"value": 0, "probability": 0.5}, {"value": 0, "probability": 0.5}],
        },
        {"type": "score", "score": 0.5, "probabilities": [{"value": 0, "probability": 0.5}]},
    ],
)
@pytest.mark.anyio
async def test_openai_malformed_score(entry: dict[str, Any]) -> None:
    async with _mock_client(lambda _: _json_response({"answers": [{"name": "q", **entry}]})) as client:
        response = await OpenAIDecisionsClassifier(client=client).classify(
            "sample", {"q": Score(levels=("low", "high"))}
        )
    assert isinstance(response["q"], RefusalAnswer)


@pytest.mark.anyio
async def test_openai_level_limit() -> None:
    classifier = OpenAIDecisionsClassifier(api_key="test-token-placeholder")
    with pytest.raises(ValueError, match="10 levels"):
        await classifier.classify("sample", {"q": Score(levels=[str(i) for i in range(11)])})


@pytest.mark.anyio
async def test_vertex_custom_endpoint_requires_explicit_auth() -> None:
    classifier = GeminiDecisionsClassifier(vertexai=True, project="proj", base_url="https://proxy.example.test")
    with pytest.raises(ValueError, match="token_provider"):
        await classifier.classify("sample", {"q": Binary()})


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "noul", "noul": 0.9, "confidence": 1.1},
        {"type": "noul", "noul": 0.9, "confidence": True},
        {"type": "noul", "probability": 0.9},
        {"type": "predicate", "noul": 0.9},
    ],
)
@pytest.mark.anyio
async def test_gemini_rejects_malformed_binary_answers(entry: dict[str, Any]) -> None:
    async with _mock_client(lambda _: _json_response({"answers": {"q": entry}})) as client:
        response = await GeminiDecisionsClassifier(client=client).classify("sample", {"q": Binary()})
    assert isinstance(response["q"], RefusalAnswer)

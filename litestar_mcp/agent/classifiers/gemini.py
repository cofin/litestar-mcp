"""Gemini Decisions API classifier adapter over ``httpx2``."""

import os
import re
from inspect import isawaitable
from typing import TYPE_CHECKING, Any

import anyio

from litestar_mcp.agent.classifiers._types import (
    ClassifierResponse,
    Question,
    _decode_decisions_response,
    _encode_question,
    validate_questions,
)
from litestar_mcp.agent.providers._http import (
    ProviderStreamError,
    ProviderTransport,
)
from litestar_mcp.core.exceptions import MissingDependencyError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import httpx2
    from typing_extensions import Self

__all__ = ("GeminiDecisionsClassifier",)

_DEVELOPER_BASE_URL = "https://generativelanguage.googleapis.com"
_VERTEX_GLOBAL_BASE_URL = "https://aiplatform.googleapis.com"
_VERTEX_REP_LOCATIONS: "frozenset[str]" = frozenset({"us", "eu"})
_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GeminiDecisionsClassifier:
    """Single-pass classifier backed by the Gemini Decisions API on Developer API or Vertex AI."""

    def __init__(
        self,
        model: "str" = "gemini-decision-2",
        *,
        api_key: "str | None" = None,
        vertexai: "bool" = False,
        project: "str | None" = None,
        location: "str" = "global",
        base_url: "str | None" = None,
        token_provider: "Callable[[], Awaitable[str] | str] | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        timeout: "float" = 30.0,
    ) -> "None":
        """Initialize the Gemini Decisions API classifier."""
        self.model = model
        self.vertexai = vertexai
        self.location = location
        self.token_provider = token_provider
        self._client_supplies_auth = client is not None
        self._transport = ProviderTransport(client=client, timeout=timeout)

        if base_url is not None:
            self.base_url = base_url.rstrip("/")
        elif vertexai:
            self.base_url = _resolve_vertex_base_url(location)
        else:
            self.base_url = _DEVELOPER_BASE_URL

        if vertexai:
            self.api_key: str | None = api_key
            self.project: str | None = project if project is not None else os.getenv("GOOGLE_CLOUD_PROJECT")
            self.url = (
                f"{self.base_url}/v1beta1/projects/{self.project}/locations/{self.location}/decisions"
                if self.project
                else ""
            )
        else:
            self.project = project
            self.api_key = (
                api_key
                if api_key is not None
                else (
                    (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
                    if base_url is None and client is None
                    else None
                )
            )
            self.url = f"{self.base_url}/v1beta/decisions"

    async def __aenter__(self) -> "Self":
        """Enter the asynchronous context manager."""
        return self

    async def __aexit__(self, *args: "object") -> "None":
        """Close the internally owned HTTP client on context exit."""
        await self.aclose()

    async def aclose(self) -> "None":
        """Close an internally created ``httpx2.AsyncClient``."""
        await self._transport.aclose()

    async def classify(self, content: "str", questions: "Mapping[str, Question]") -> "ClassifierResponse":
        """Evaluate ``questions`` against ``content`` in a single Decisions API pass."""
        validated = validate_questions(questions)
        if self.vertexai and not self.project:
            msg = "Vertex AI Gemini Decisions API requires a project"
            raise ValueError(msg)

        headers = await self._auth_headers()
        payload = {
            "model": self.model,
            "input": content,
            "questions": {
                qid: _encode_question(qid, question, default_description="") for qid, question in validated.items()
            },
        }
        raw = await self._transport.post_json(
            self.url,
            headers=headers,
            payload=payload,
            error_message="Gemini Decisions API returned invalid JSON",
        )
        return _decode_decisions_response(
            raw,
            validated,
            default_model=self.model,
            provider_label="Gemini Decisions API",
            usage_keys=("usage_metadata", "usage"),
            input_token_keys=("prompt_token_count", "promptTokenCount", "input_tokens"),
            output_token_keys=("candidates_token_count", "candidatesTokenCount", "output_tokens"),
            error_cls=ProviderStreamError,
        )

    async def _auth_headers(self) -> "dict[str, str]":
        if self.vertexai:
            if self.token_provider is not None:
                token_or_coro = self.token_provider()
                access_token = await token_or_coro if isawaitable(token_or_coro) else token_or_coro
                if not access_token:
                    msg = "Vertex AI token_provider returned an empty token"
                    raise ValueError(msg)
                return {"Authorization": f"Bearer {access_token}"}
            if self._client_supplies_auth:
                return {}
            if self.base_url != _resolve_vertex_base_url(self.location):
                msg = "Custom Vertex AI endpoints require a token_provider or authenticated client"
                raise ValueError(msg)
            access_token = await self._resolve_adc_token()
            return {"Authorization": f"Bearer {access_token}"}

        if self.api_key:
            return {"x-goog-api-key": self.api_key}
        if self._client_supplies_auth:
            return {}
        msg = "Gemini Decisions API requires an API key"
        raise ValueError(msg)

    async def _resolve_adc_token(self) -> "str":
        try:
            import google.auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
        except ImportError as exc:
            raise MissingDependencyError(package="google-auth", extra="google-genai") from exc

        return await anyio.to_thread.run_sync(_fetch_adc_token, google.auth, GoogleAuthRequest)


def _resolve_vertex_base_url(location: "str") -> "str":
    if not re.fullmatch(r"[a-z][a-z0-9-]*", location):
        msg = "Invalid Vertex AI location"
        raise ValueError(msg)
    if location == "global":
        return _VERTEX_GLOBAL_BASE_URL
    if location in _VERTEX_REP_LOCATIONS:
        return f"https://aiplatform.{location}.rep.googleapis.com"
    return f"https://{location}-aiplatform.googleapis.com"


def _fetch_adc_token(google_auth: "Any", request_cls: "Any") -> "str":
    credentials, _ = google_auth.default(scopes=[_CLOUD_PLATFORM_SCOPE])
    if not credentials.valid or not credentials.token:
        credentials.refresh(request_cls())
    token = credentials.token
    if not isinstance(token, str) or not token:
        msg = "Google Application Default Credentials returned an empty access token"
        raise ValueError(msg)
    return token

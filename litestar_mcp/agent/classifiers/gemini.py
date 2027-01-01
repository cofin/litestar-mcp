"""Gemini Decisions API classifier adapter over ``httpx``."""

import os
from inspect import isawaitable
from typing import TYPE_CHECKING

from litestar_mcp.agent.classifiers._types import (
    ClassifierResponse,
    Question,
    _decode_decisions_response,
    _encode_question,
    validate_questions,
)
from litestar_mcp.agent.providers._http import ProviderStreamError, ProviderTransport
from litestar_mcp.agent.providers.google import _DEVELOPER_BASE_URL, _resolve_adc_token, _resolve_vertex_base_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from typing import Self

    import httpx

__all__ = ("GeminiDecisionsClassifier",)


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
        client: "httpx.AsyncClient | None" = None,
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
        """Close an internally created ``httpx.AsyncClient``."""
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
            self.url, headers=headers, payload=payload, error_message="Gemini Decisions API returned invalid JSON"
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
            access_token = await _resolve_adc_token()
            return {"Authorization": f"Bearer {access_token}"}

        if self.api_key:
            return {"x-goog-api-key": self.api_key}
        if self._client_supplies_auth:
            return {}
        msg = "Gemini Decisions API requires an API key"
        raise ValueError(msg)

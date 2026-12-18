"""OpenAI Decisions API classifier adapter over ``httpx2``."""

import os
from typing import TYPE_CHECKING, Any

from litestar_mcp.agent.classifiers._types import (
    Binary,
    Choice,
    ClassifierResponse,
    Question,
    _decode_decisions_response,
    validate_questions,
)
from litestar_mcp.agent.providers._http import (
    ProviderStreamError,
    ProviderTransport,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx2
    from typing_extensions import Self

__all__ = ("OpenAIDecisionsClassifier",)

_MAX_SCORE_LEVELS = 10
_OPENAI_BASE_URL = "https://api.openai.com/v1"


class OpenAIDecisionsClassifier:
    """Single-pass classifier backed by the OpenAI Decisions API endpoint."""

    def __init__(
        self,
        model: "str" = "gpt-6-luna",
        *,
        api_key: "str | None" = None,
        base_url: "str" = _OPENAI_BASE_URL,
        client: "httpx2.AsyncClient | None" = None,
        timeout: "float" = 30.0,
    ) -> "None":
        """Initialize the OpenAI Decisions API classifier."""
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.url = f"{self.base_url}/decisions"
        self._client_supplies_auth = client is not None
        self._transport = ProviderTransport(client=client, timeout=timeout)
        self.api_key: str | None = (
            api_key
            if api_key is not None
            else (os.getenv("OPENAI_API_KEY") if self.base_url == _OPENAI_BASE_URL and client is None else None)
        )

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
        """Evaluate ``questions`` against ``content`` in a single OpenAI Decisions pass."""
        validated = validate_questions(questions)
        headers = self._auth_headers()
        payload = {
            "model": self.model,
            "input": content,
            "questions": [self._encode_question(qid, question) for qid, question in validated.items()],
        }
        raw = await self._transport.post_json(
            self.url,
            headers=headers,
            payload=payload,
            error_message="OpenAI Decisions API returned invalid JSON",
        )
        return _decode_decisions_response(
            raw,
            validated,
            default_model=self.model,
            provider_label="OpenAI Decisions API",
            named_answers=True,
            error_cls=ProviderStreamError,
        )

    def _auth_headers(self) -> "dict[str, str]":
        if not self.api_key:
            if self._client_supplies_auth:
                return {}
            msg = "OpenAI Decisions API requires an API key"
            raise ValueError(msg)
        return {"Authorization": f"Bearer {self.api_key}"}

    @staticmethod
    def _encode_question(name: str, question: Question) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "instructions": question.instructions or name}
        if isinstance(question, Binary):
            payload["type"] = "predicate"
        elif isinstance(question, Choice):
            payload["type"] = "choice"
            criteria = question.criteria or {}
            payload["choices"] = [
                {"value": label, "description": criteria[label]} if label in criteria else {"value": label}
                for label in question.labels
            ]
        else:
            if len(question.levels) > _MAX_SCORE_LEVELS:
                msg = f"OpenAI Decisions accepts at most {_MAX_SCORE_LEVELS} levels for {name!r}"
                raise ValueError(msg)
            payload["type"] = "score"
            payload["levels"] = [
                {"label": str(index), "description": level} for index, level in enumerate(question.levels)
            ]
        return payload

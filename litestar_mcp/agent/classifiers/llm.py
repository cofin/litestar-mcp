"""Model-agnostic LLM classifier built over ``ModelClient``."""

from typing import TYPE_CHECKING, Any

import msgspec

from litestar_mcp.agent.classifiers._types import (
    Binary,
    Choice,
    ClassifierResponse,
    Question,
    _decode_answer,
    validate_questions,
)
from litestar_mcp.agent.models import stream_turn_with_options
from litestar_mcp.agent.providers._http import ProviderStreamError, decode_json_object
from litestar_mcp.agent.spec import AgentMessage
from litestar_mcp.core.serialization import encode_json

if TYPE_CHECKING:
    from collections.abc import Mapping

    from litestar_mcp.agent.models import GenerationOptions, ModelClient, ModelDelta

__all__ = ("LlmClassifier",)

_CODE_FENCE_PREFIX = "```"
_TRUNCATED_FINISH_REASONS: "frozenset[str]" = frozenset({"MAX_TOKENS", "max_tokens", "length"})


class LlmClassifier:
    """Single-pass JSON classifier backed by any ``ModelClient``."""

    def __init__(
        self,
        model: "ModelClient",
        *,
        system_instruction: "str | None" = None,
        options: "GenerationOptions | None" = None,
    ) -> "None":
        """Initialize the LLM classifier.

        Args:
            model: Underlying ``ModelClient`` used to generate structured JSON answers.
            system_instruction: Optional caller-provided guidance prepended to the
                classification prompt.
            options: Optional per-turn generation overrides passed when supported by
                ``model``.
        """
        self.model = model
        self.system_instruction = system_instruction
        self.options = options

    async def classify(self, content: "str", questions: "Mapping[str, Question]") -> "ClassifierResponse":
        """Evaluate ``questions`` against ``content`` in a single model turn."""
        validated = validate_questions(questions)
        instruction = _build_classification_prompt(validated, self.system_instruction)
        text, usage = await self._consume_stream(instruction, content)
        if usage.finish_reason is not None and usage.finish_reason in _TRUNCATED_FINISH_REASONS:
            raise self._truncation_error(usage.finish_reason, usage)

        cleaned_text = _strip_json_fence(text)
        decoded = decode_json_object(cleaned_text, "LlmClassifier model returned invalid JSON")
        raw_answers = (
            decoded["answers"] if "answers" not in validated and isinstance(decoded.get("answers"), dict) else decoded
        )
        answers = {qid: _decode_answer(raw_answers.get(qid), question) for qid, question in validated.items()}

        response_model = usage.response_model
        if response_model is None:
            model_attr = getattr(self.model, "model", None)
            if isinstance(model_attr, str) and model_attr:
                response_model = model_attr

        return ClassifierResponse(
            answers=answers,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            thought_tokens=usage.thought_tokens,
            model=response_model,
            finish_reason=usage.finish_reason,
            raw_usage=usage.to_raw_usage(),
        )

    async def _consume_stream(self, instruction: "str", content: "str") -> "tuple[str, _StreamUsage]":
        chunks: list[str] = []
        usage = _StreamUsage()
        try:
            async for delta in stream_turn_with_options(
                self.model,
                system_instruction=instruction,
                messages=[AgentMessage(role="user", content=content)],
                tools=(),
                options=self.options,
            ):
                if delta.event_type == "delta" and delta.text:
                    chunks.append(delta.text)
                elif delta.event_type == "usage":
                    usage.record(delta)
        except ProviderStreamError as exc:
            reason = usage.finish_reason or exc.finish_reason
            if reason is not None and reason in _TRUNCATED_FINISH_REASONS:
                raise self._truncation_error(reason, usage) from exc
            raise
        return "".join(chunks), usage

    def _truncation_error(self, finish_reason: "str", usage: "_StreamUsage") -> "ProviderStreamError":
        details = [f"finish_reason={finish_reason}"]
        if usage.has_usage:
            details.append(f"output_tokens={usage.output_tokens}")
        if usage.thought_tokens is not None:
            details.append(f"thought_tokens={usage.thought_tokens}")
        if self.options is not None and self.options.max_tokens is not None:
            details.append(f"max_tokens={self.options.max_tokens}")
        msg = f"LlmClassifier response was truncated ({', '.join(details)})"
        return ProviderStreamError(msg, finish_reason=finish_reason)


class _StreamUsage(msgspec.Struct):
    has_usage: bool = False
    input_tokens: int | None = None
    output_tokens: int = 0
    thought_tokens: int | None = None
    response_model: str | None = None
    finish_reason: str | None = None

    def record(self, delta: "ModelDelta") -> "None":
        self.has_usage = True
        if delta.prompt_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + delta.prompt_tokens
        if delta.completion_tokens is not None:
            self.output_tokens += delta.completion_tokens
        if delta.thought_tokens is not None:
            self.thought_tokens = (self.thought_tokens or 0) + delta.thought_tokens
        if isinstance(delta.response_model, str) and delta.response_model:
            self.response_model = delta.response_model
        if isinstance(delta.finish_reason, str) and delta.finish_reason:
            self.finish_reason = delta.finish_reason

    def to_raw_usage(self) -> "dict[str, Any] | None":
        if not self.has_usage:
            return None
        raw_usage: dict[str, Any] = {"completion_tokens": self.output_tokens}
        if self.input_tokens is not None:
            raw_usage["prompt_tokens"] = self.input_tokens
        if self.thought_tokens is not None:
            raw_usage["thought_tokens"] = self.thought_tokens
        return raw_usage


def _build_classification_prompt(
    questions: "Mapping[str, Question]",
    system_instruction: "str | None",
) -> "str":
    question_specs = {qid: _describe_question(question) for qid, question in questions.items()}
    questions_json = encode_json(question_specs).decode("utf-8")
    sections: list[str] = []
    if system_instruction:
        sections.append(system_instruction.strip())
    sections.append(
        "Classify the user content against each question below and respond with ONLY a valid JSON object "
        "mapping each question ID to its answer object."
    )
    sections.append(
        "Answer formats per question type:\n"
        '- choice: {"choice": "<valid label>", "probabilities": {"<label>": <float>}, "confidence": <float>}\n'
        '- binary: {"probability": <float between 0.0 and 1.0>, "confidence": <float>}\n'
        '- score: {"score": <zero-based level index, fractional values allowed>, "probabilities": {"<level>": <float>}, "confidence": <float>}\n'
        '- refusal: {"refused": true, "reason": "<explanation>"}'
    )
    sections.append(f"Questions:\n{questions_json}")
    return "\n\n".join(sections)


def _describe_question(question: "Question") -> "dict[str, Any]":
    if isinstance(question, Binary):
        spec: dict[str, Any] = {"type": "binary", "threshold": question.threshold}
        if question.instructions is not None:
            spec["instructions"] = question.instructions
        return spec
    if isinstance(question, Choice):
        spec = {"type": "choice", "labels": list(question.labels)}
        if question.instructions is not None:
            spec["instructions"] = question.instructions
        if question.criteria is not None:
            spec["criteria"] = dict(question.criteria)
        return spec
    spec = {"type": "score", "levels": list(question.levels)}
    if question.instructions is not None:
        spec["instructions"] = question.instructions
    return spec


def _strip_json_fence(text: "str") -> "str":
    stripped = text.strip()
    if stripped.startswith(_CODE_FENCE_PREFIX):
        newline_idx = stripped.find("\n")
        if newline_idx != -1:
            stripped = stripped[newline_idx + 1 :]
        elif stripped.lower().startswith("```json"):
            stripped = stripped[len("```json") :]
        else:
            stripped = stripped[len(_CODE_FENCE_PREFIX) :]
        stripped = stripped.removesuffix(_CODE_FENCE_PREFIX)
        stripped = stripped.strip()
    return stripped

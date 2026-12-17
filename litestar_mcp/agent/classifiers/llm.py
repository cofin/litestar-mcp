"""Model-agnostic LLM classifier built over ``ModelClient``."""

from typing import TYPE_CHECKING, Any

from litestar_mcp.agent.classifiers._types import (
    Binary,
    Choice,
    ClassifierResponse,
    Question,
    _decode_answer,
    validate_questions,
)
from litestar_mcp.agent.models import stream_turn_with_options
from litestar_mcp.agent.providers._http import decode_json_object
from litestar_mcp.agent.spec import AgentMessage
from litestar_mcp.core.serialization import encode_json

if TYPE_CHECKING:
    from collections.abc import Mapping

    from litestar_mcp.agent.models import GenerationOptions, ModelClient

__all__ = ("LlmClassifier",)

_CODE_FENCE_PREFIX = "```"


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
        chunks: list[str] = []
        input_tokens: int | None = None
        output_tokens = 0
        has_usage = False
        response_model: str | None = None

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
                has_usage = True
                if delta.prompt_tokens is not None:
                    input_tokens = (input_tokens or 0) + delta.prompt_tokens
                if delta.completion_tokens is not None:
                    output_tokens += delta.completion_tokens
                if isinstance(delta.response_model, str) and delta.response_model:
                    response_model = delta.response_model

        cleaned_text = _strip_json_fence("".join(chunks))
        decoded = decode_json_object(cleaned_text, "LlmClassifier model returned invalid JSON")
        raw_answers = (
            decoded["answers"] if "answers" not in validated and isinstance(decoded.get("answers"), dict) else decoded
        )
        answers = {qid: _decode_answer(raw_answers.get(qid), question) for qid, question in validated.items()}

        if response_model is None:
            model_attr = getattr(self.model, "model", None)
            if isinstance(model_attr, str) and model_attr:
                response_model = model_attr

        raw_usage: dict[str, Any] | None = None
        if has_usage:
            raw_usage = {"completion_tokens": output_tokens}
            if input_tokens is not None:
                raw_usage["prompt_tokens"] = input_tokens

        return ClassifierResponse(
            answers=answers,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=response_model,
            raw_usage=raw_usage,
        )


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

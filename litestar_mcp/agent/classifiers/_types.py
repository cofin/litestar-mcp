"""Classifier question, answer, and protocol definitions."""

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import msgspec

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = (
    "MAX_CHOICE_OPTIONS",
    "MAX_CLASSIFIER_QUESTIONS",
    "MAX_SCORE_LEVELS",
    "MIN_CHOICE_OPTIONS",
    "MIN_SCORE_LEVELS",
    "Answer",
    "Binary",
    "BinaryAnswer",
    "Choice",
    "ChoiceAnswer",
    "Classifier",
    "ClassifierResponse",
    "Question",
    "RefusalAnswer",
    "Score",
    "ScoreAnswer",
    "validate_questions",
)

_ROUNDING_TOLERANCE = 1e-6

MIN_CHOICE_OPTIONS = 2
"""Minimum number of labels allowed in a ``Choice`` question."""
MAX_CHOICE_OPTIONS = 255
"""Maximum number of labels allowed in a ``Choice`` question."""
MIN_SCORE_LEVELS = 2
"""Minimum number of rubric levels allowed in a ``Score`` question."""
MAX_SCORE_LEVELS = 255
"""Maximum number of rubric levels allowed in a ``Score`` question."""
MAX_CLASSIFIER_QUESTIONS = 1000
"""Maximum number of questions evaluated in a single classifier call."""


class Choice(msgspec.Struct, frozen=True, kw_only=True):
    """Multiple-choice classification question across 2 to 255 mutually exclusive labels."""

    labels: "tuple[str, ...] | list[str]"
    """Candidate mutually exclusive labels for classification."""
    instructions: "str | None" = None
    """Optional question-specific guidance for selecting a label."""
    criteria: "dict[str, str] | None" = None
    """Optional per-label evaluation criteria keyed by label name."""

    def __post_init__(self) -> "None":
        """Validate label bounds, non-empty uniqueness, and criteria keys."""
        if not (MIN_CHOICE_OPTIONS <= len(self.labels) <= MAX_CHOICE_OPTIONS):
            msg = f"Choice labels must contain between {MIN_CHOICE_OPTIONS} and {MAX_CHOICE_OPTIONS} options"
            raise ValueError(msg)
        seen: set[str] = set()
        for label in self.labels:
            if not isinstance(label, str) or not label.strip():
                msg = "Choice labels must be non-empty strings"
                raise ValueError(msg)
            if label in seen:
                msg = f"Choice labels must be unique; duplicate label {label!r}"
                raise ValueError(msg)
            seen.add(label)
        if self.criteria is not None:
            unknown = set(self.criteria) - seen
            if unknown:
                msg = f"Choice criteria keys must match declared labels; unknown keys: {sorted(unknown)!r}"
                raise ValueError(msg)


class Binary(msgspec.Struct, frozen=True, kw_only=True):
    """Yes/no binary classification question evaluated against a probability threshold."""

    instructions: "str | None" = None
    """Optional evaluation prompt describing the binary condition."""
    threshold: "float" = 0.5
    """Probability cutoff at or above which the binary decision passes."""

    def __post_init__(self) -> "None":
        """Validate that threshold is a non-bool number in ``[0.0, 1.0]``."""
        threshold = self.threshold
        if type(threshold) not in (int, float) or not (0.0 <= threshold <= 1.0):
            msg = "Binary threshold must be a numeric float between 0.0 and 1.0"
            raise ValueError(msg)


class Score(msgspec.Struct, frozen=True, kw_only=True):
    """Rubric scoring question across 2 to 255 ordered levels."""

    levels: "tuple[str, ...] | list[str]"
    """Ordered rubric level descriptions from lowest to highest score."""
    instructions: "str | None" = None
    """Optional rubric evaluation instructions for scoring the content."""

    def __post_init__(self) -> "None":
        """Validate level count bounds and non-empty string entries."""
        if not (MIN_SCORE_LEVELS <= len(self.levels) <= MAX_SCORE_LEVELS):
            msg = f"Score levels must contain between {MIN_SCORE_LEVELS} and {MAX_SCORE_LEVELS} levels"
            raise ValueError(msg)
        for level in self.levels:
            if not isinstance(level, str) or not level.strip():
                msg = "Score levels must be non-empty strings"
                raise ValueError(msg)


Question = Choice | Binary | Score


class ChoiceAnswer(msgspec.Struct, frozen=True, kw_only=True):
    """Decoded multiple-choice classification result."""

    choice: "str"
    """Selected label with the highest probability."""
    probabilities: "dict[str, float]" = msgspec.field(default_factory=dict)
    """Per-label probability distribution returned by the classifier."""
    confidence: "float | None" = None
    """Optional model confidence score for the selected choice."""


class BinaryAnswer(msgspec.Struct, frozen=True, kw_only=True):
    """Decoded binary classification result with threshold evaluation."""

    probability: "float"
    """Calibrated probability that the binary condition holds."""
    passed: "bool"
    """Whether the probability meets or exceeds the question threshold."""
    confidence: "float | None" = None
    """Optional model confidence score for the binary prediction."""


class ScoreAnswer(msgspec.Struct, frozen=True, kw_only=True):
    """Decoded rubric scoring result across ordered levels."""

    score: "float"
    """Expected or rubric score computed across ordered levels."""
    legend: "tuple[str, ...]" = ()
    """Ordered level labels corresponding to the rubric scale."""
    probabilities: "dict[str, float]" = msgspec.field(default_factory=dict)
    """Per-level probability distribution returned by the classifier."""
    confidence: "float | None" = None
    """Optional model confidence score for the rubric evaluation."""


class RefusalAnswer(msgspec.Struct, frozen=True, kw_only=True):
    """Refusal or undecodable entry returned for an individual question."""

    reason: "str"
    """Human-readable explanation describing why the question was refused."""
    raw_payload: "dict[str, Any] | None" = None
    """Optional raw provider entry preserved for diagnostic inspection."""


Answer = ChoiceAnswer | BinaryAnswer | ScoreAnswer | RefusalAnswer


class ClassifierResponse(msgspec.Struct, frozen=True, kw_only=True):
    """Aggregated classifier answers and token accounting for one batch."""

    answers: "dict[str, Answer]"
    """Decoded answers mapped by question identifier."""
    input_tokens: "int | None" = None
    """Input token count reported by the classifier backend, if available."""
    output_tokens: "int" = 0
    """Output token count reported by the classifier backend."""
    thought_tokens: "int | None" = None
    """Reasoning token count reported by the classifier backend, if available."""
    model: "str | None" = None
    """Resolved model identifier returned or configured for classification."""
    finish_reason: "str | None" = None
    """Terminal stop or finish reason reported by the classifier backend, if available."""
    raw_usage: "dict[str, Any] | None" = None
    """Optional raw usage metadata mapping from the provider response."""

    def __getitem__(self, key: "str") -> "Answer":
        """Return the answer for ``key``, raising ``KeyError`` if absent."""
        return self.answers[key]

    def get(self, key: "str") -> "Answer | None":
        """Return the answer for ``key``, or ``None`` if absent."""
        return self.answers.get(key)


@runtime_checkable
class Classifier(Protocol):
    """Asynchronous protocol implemented by all single-pass and LLM classifiers."""

    async def classify(self, content: "str", questions: "Mapping[str, Question]") -> "ClassifierResponse":
        """Evaluate ``questions`` against ``content`` and return decoded answers."""
        ...


def validate_questions(questions: "Mapping[str, Question]") -> "dict[str, Question]":
    """Validate batch size, question identifiers, and question types before dispatch."""
    if not (1 <= len(questions) <= MAX_CLASSIFIER_QUESTIONS):
        msg = f"Classifier requires between 1 and {MAX_CLASSIFIER_QUESTIONS} questions"
        raise ValueError(msg)
    validated: dict[str, Question] = {}
    for key, question in questions.items():
        if not isinstance(key, str) or not key.strip():
            msg = "Classifier question keys must be non-empty strings"
            raise ValueError(msg)
        raw_question: Any = question
        if not isinstance(raw_question, (Choice, Binary, Score)):
            msg = f"Unsupported question type for {key!r}: {type(raw_question).__name__}"
            raise TypeError(msg)
        validated[key] = raw_question
    return validated


def _encode_question(name: str, question: Question, *, default_description: str | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"instructions": question.instructions or name}
    if isinstance(question, Binary):
        payload["type"] = "noul"
    elif isinstance(question, Choice):
        payload["type"] = "choice"
        criteria = question.criteria or {}
        payload["criteria"] = {label: criteria.get(label, default_description) for label in question.labels}
    else:
        payload["type"] = "score"
        payload["criteria"] = list(question.levels)
    return payload


def _decode_decisions_response(
    raw: "dict[str, Any]",
    questions: "Mapping[str, Question]",
    *,
    default_model: "str",
    provider_label: "str",
    named_answers: bool = False,
    usage_keys: "tuple[str, ...]" = ("usage", "usage_metadata"),
    input_token_keys: "tuple[str, ...]" = ("input_tokens", "prompt_tokens", "prompt_token_count", "promptTokenCount"),
    output_token_keys: "tuple[str, ...]" = (
        "output_tokens",
        "completion_tokens",
        "candidates_token_count",
        "candidatesTokenCount",
    ),
    error_cls: "type[Exception]" = ValueError,
) -> "ClassifierResponse":
    raw_answers = raw.get("answers")
    if named_answers:
        if not isinstance(raw_answers, list):
            msg = f"{provider_label} response is missing an answers list"
            raise error_cls(msg)
        indexed: dict[str, Any] = {}
        for entry in raw_answers:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or name not in questions or name in indexed:
                msg = f"{provider_label} returned an invalid or duplicate answer name"
                raise error_cls(msg)
            indexed[name] = entry
        raw_answers = indexed
    if not isinstance(raw_answers, dict):
        msg = f"{provider_label} response is missing an answers mapping"
        raise error_cls(msg)

    answers = {
        qid: _decode_answer(raw_answers.get(qid), question, binary_type="predicate" if named_answers else "noul")
        for qid, question in questions.items()
    }
    usage_meta: Any = None
    for usage_key in usage_keys:
        candidate = raw.get(usage_key)
        if isinstance(candidate, dict):
            usage_meta = candidate
            break
    raw_usage = dict(usage_meta) if isinstance(usage_meta, dict) else None
    input_tokens = _extract_token_count(raw_usage, input_token_keys)
    output_tokens = _extract_token_count(raw_usage, output_token_keys) or 0
    response_model = raw.get("model") if isinstance(raw.get("model"), str) else default_model
    return ClassifierResponse(
        answers=answers,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=response_model,
        raw_usage=raw_usage,
    )


def _decode_answer(raw_entry: "Any", question: "Question", *, binary_type: str | None = None) -> "Answer":
    if not isinstance(raw_entry, dict):
        reason = "Missing answer for question" if raw_entry is None else "Invalid answer payload"
        return RefusalAnswer(reason=reason)

    refusal_reason = _extract_refusal_reason(raw_entry)
    if refusal_reason is not None:
        return RefusalAnswer(reason=refusal_reason, raw_payload=dict(raw_entry))

    confidence = _extract_float(raw_entry.get("confidence"))
    probabilities = raw_entry.get("probabilities")
    if binary_type is not None:
        error = _decision_error(raw_entry, question, binary_type, confidence)
        if error:
            return RefusalAnswer(reason=error, raw_payload=raw_entry)
    if isinstance(question, Binary):
        key = "noul" if binary_type == "noul" else "probability"
        return _decode_binary_answer(raw_entry, question, confidence, key)
    distribution = (
        _extract_probabilities(probabilities)
        if binary_type is None
        else _decision_probabilities(probabilities, question, named=binary_type == "predicate")
    )
    if distribution is None:
        return RefusalAnswer(reason="Invalid probabilities", raw_payload=raw_entry)
    return (
        _decode_choice_answer(raw_entry, question, distribution, confidence)
        if isinstance(question, Choice)
        else _decode_score_answer(raw_entry, question, distribution, confidence)
    )


def _decision_error(
    entry: dict[str, Any], question: Question, binary_type: str, confidence: float | None
) -> str | None:
    expected = binary_type if isinstance(question, Binary) else "choice" if isinstance(question, Choice) else "score"
    if entry.get("type") != expected:
        return "Invalid answer type"
    if entry.get("confidence") is not None and confidence is None:
        return "Invalid confidence"
    if isinstance(question, Choice) and "choice" not in entry:
        return "Missing choice"
    return None


def _decision_probabilities(value: Any, question: Choice | Score, *, named: bool) -> dict[str, float] | None:
    labels = question.labels if isinstance(question, Choice) else question.levels
    if named:
        if not isinstance(value, list):
            return None
        indexed: dict[str, Any] = {}
        for item in value:
            key = item.get("value") if isinstance(item, dict) else None
            if type(key) is not (str if isinstance(question, Choice) else int) or str(key) in indexed:
                return None
            indexed[str(key)] = item.get("probability")
        value = indexed
    if not isinstance(value, dict) or len(value) != len(labels):
        return None
    result: dict[str, float] = {}
    for index, label in enumerate(labels):
        key = label if isinstance(question, Choice) else str(index)
        probability = _extract_float(value.get(key))
        if probability is None:
            return None
        result[label] = probability
    return result


def _decode_binary_answer(
    raw_entry: "dict[str, Any]",
    question: "Binary",
    confidence: "float | None",
    key: str,
) -> "Answer":
    probability = _extract_float(raw_entry.get(key))
    if probability is None:
        return RefusalAnswer(reason="Missing or invalid binary probability", raw_payload=dict(raw_entry))
    return BinaryAnswer(
        probability=probability,
        passed=probability >= question.threshold,
        confidence=confidence,
    )


def _decode_choice_answer(
    raw_entry: "dict[str, Any]",
    question: "Choice",
    probabilities: "dict[str, float]",
    confidence: "float | None",
) -> "Answer":
    choice_val = raw_entry.get("choice") if isinstance(raw_entry.get("choice"), str) else raw_entry.get("label")
    if not isinstance(choice_val, str) or choice_val not in question.labels:
        return RefusalAnswer(reason="Missing or invalid choice label", raw_payload=dict(raw_entry))
    return ChoiceAnswer(
        choice=choice_val,
        probabilities=probabilities,
        confidence=confidence,
    )


def _decode_score_answer(
    raw_entry: "dict[str, Any]",
    question: "Score",
    probabilities: "dict[str, float]",
    confidence: "float | None",
) -> "Answer":
    score_val = _extract_float(raw_entry.get("score"), len(question.levels) - 1)
    if score_val is None:
        return RefusalAnswer(reason="Missing or invalid rubric score", raw_payload=dict(raw_entry))
    raw_legend = raw_entry.get("legend")
    legend = (
        tuple(raw_legend)
        if isinstance(raw_legend, list) and all(isinstance(item, str) for item in raw_legend)
        else tuple(question.levels)
    )
    return ScoreAnswer(
        score=score_val,
        legend=legend,
        probabilities=probabilities,
        confidence=confidence,
    )


def _extract_refusal_reason(raw_entry: "dict[str, Any]") -> "str | None":
    if raw_entry.get("refused") or raw_entry.get("type") == "refusal":
        reason = raw_entry.get("reason") or raw_entry.get("refusal") or raw_entry.get("message")
        return str(reason) if reason else "Question refused"
    if "refusal" in raw_entry and raw_entry["refusal"] is not None:
        return str(raw_entry["refusal"])
    if "error" in raw_entry and raw_entry["error"] is not None:
        err = raw_entry["error"]
        if isinstance(err, dict):
            return str(err.get("message") or err.get("reason") or err)
        return str(err)
    return None


def _extract_float(value: "Any", maximum: float = 1.0) -> "float | None":
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not -_ROUNDING_TOLERANCE <= value <= maximum + _ROUNDING_TOLERANCE:
        return None
    return min(max(float(value), 0.0), float(maximum))


def _extract_probabilities(value: "Any") -> "dict[str, float]":
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for key, item in value.items():
        parsed = _extract_float(item)
        if isinstance(key, str) and parsed is not None:
            result[key] = parsed
    return result


def _non_negative_int(value: "Any") -> "int | None":
    if type(value) is int and value >= 0:
        return value
    return None


def _extract_token_count(usage: "dict[str, Any] | None", keys: "tuple[str, ...]") -> "int | None":
    if usage is None:
        return None
    for key in keys:
        count = _non_negative_int(usage.get(key))
        if count is not None:
            return count
    return None

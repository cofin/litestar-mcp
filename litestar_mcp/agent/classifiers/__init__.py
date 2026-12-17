"""Single-pass classifier protocols, schemas, and provider adapters."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.agent.classifiers._types import Binary as Binary
    from litestar_mcp.agent.classifiers._types import BinaryAnswer as BinaryAnswer
    from litestar_mcp.agent.classifiers._types import Choice as Choice
    from litestar_mcp.agent.classifiers._types import ChoiceAnswer as ChoiceAnswer
    from litestar_mcp.agent.classifiers._types import Classifier as Classifier
    from litestar_mcp.agent.classifiers._types import ClassifierResponse as ClassifierResponse
    from litestar_mcp.agent.classifiers._types import RefusalAnswer as RefusalAnswer
    from litestar_mcp.agent.classifiers._types import Score as Score
    from litestar_mcp.agent.classifiers._types import ScoreAnswer as ScoreAnswer
    from litestar_mcp.agent.classifiers.gemini import (
        GeminiDecisionsClassifier as GeminiDecisionsClassifier,
    )
    from litestar_mcp.agent.classifiers.llm import LlmClassifier as LlmClassifier
    from litestar_mcp.agent.classifiers.openai import (
        OpenAIDecisionsClassifier as OpenAIDecisionsClassifier,
    )
    from litestar_mcp.agent.classifiers.typesafe import (
        TypesafeDecisionsClassifier as TypesafeDecisionsClassifier,
    )

__all__ = (
    "Binary",
    "BinaryAnswer",
    "Choice",
    "ChoiceAnswer",
    "Classifier",
    "ClassifierResponse",
    "GeminiDecisionsClassifier",
    "LlmClassifier",
    "OpenAIDecisionsClassifier",
    "RefusalAnswer",
    "Score",
    "ScoreAnswer",
    "TypesafeDecisionsClassifier",
)

_EXPORT_MODULES: "dict[str, str]" = {
    "Binary": "_types",
    "BinaryAnswer": "_types",
    "Choice": "_types",
    "ChoiceAnswer": "_types",
    "Classifier": "_types",
    "ClassifierResponse": "_types",
    "GeminiDecisionsClassifier": "gemini",
    "LlmClassifier": "llm",
    "OpenAIDecisionsClassifier": "openai",
    "RefusalAnswer": "_types",
    "Score": "_types",
    "ScoreAnswer": "_types",
    "TypesafeDecisionsClassifier": "typesafe",
}


def __getattr__(name: "str") -> "Any":
    """Lazily load the selected classifier type or adapter symbol on first access."""
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    module = importlib.import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> "list[str]":
    """Return available module attributes including lazy exports."""
    return sorted({*globals(), *__all__})

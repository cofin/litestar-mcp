"""Optional A2A integration backed by the official SDK."""

try:
    import a2a as _a2a
except ImportError as exc:  # pragma: no cover - exercised by clean-wheel smoke tests
    from litestar_mcp.core.exceptions import MissingDependencyError

    raise MissingDependencyError(package="a2a-sdk", extra="a2a") from exc

from litestar_mcp.a2a.a2ui import (
    A2UI_A2A_EXTENSION,
    A2UI_A2A_MIME_TYPE,
    X_A2A_EXTENSION_HEADER,
    A2AA2UIConfig,
    attach_a2ui_extension,
    build_a2ui_agent_extension,
    decode_a2ui_data_part,
    encode_a2ui_data_part,
    extract_a2a_a2ui_capabilities,
    extract_a2a_a2ui_data_model,
    is_a2ui_data_part,
    parse_a2a_extension_headers,
)
from litestar_mcp.a2a.config import A2AConfig
from litestar_mcp.a2a.file_uri_policy import FileUriPolicy, FileUriPolicyError
from litestar_mcp.a2a.plugin import BoundedInMemoryTaskStore, LitestarA2A
from litestar_mcp.a2a.telemetry import build_a2a_plugins

__all__ = (
    "A2UI_A2A_EXTENSION",
    "A2UI_A2A_MIME_TYPE",
    "X_A2A_EXTENSION_HEADER",
    "A2AA2UIConfig",
    "A2AConfig",
    "BoundedInMemoryTaskStore",
    "FileUriPolicy",
    "FileUriPolicyError",
    "LitestarA2A",
    "attach_a2ui_extension",
    "build_a2a_plugins",
    "build_a2ui_agent_extension",
    "decode_a2ui_data_part",
    "encode_a2ui_data_part",
    "extract_a2a_a2ui_capabilities",
    "extract_a2a_a2ui_data_model",
    "is_a2ui_data_part",
    "parse_a2a_extension_headers",
)

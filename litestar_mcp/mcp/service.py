# ruff: noqa: PLR0915, C901
"""MCP service layer handler."""

import asyncio
import base64
import contextlib
import contextvars
import copy
import inspect
import logging
import math
import re
import secrets
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, TypeGuard, TypeVar, cast, get_type_hints, overload

import anyio
import msgspec
from litestar import Request
from litestar.exceptions import SerializationException
from litestar.stores.base import Store  # noqa: TC002
from litestar.stores.memory import MemoryStore

from litestar_mcp.core._cursor import decode_cursor, encode_cursor
from litestar_mcp.core.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    JSONRPCError,
    JSONRPCErrorException,
)
from litestar_mcp.core.schema_builder import _apply_annotation_metas, cached_schema_for_handler
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.sse import LOG_LEVEL_SEVERITY, log_level_allows, validate_log_level
from litestar_mcp.mcp.config import SUPPORTED_PROTOCOL_VERSIONS, UI_EXTENSION, UI_MIME_TYPE
from litestar_mcp.mcp.content import (
    MCPBlobResource,
    MCPInputRequiredResult,
    MCPResourceLink,
    MCPToolResult,
    _ConfirmationRequired,
    enforce_blob_size,
    is_content_block,
    normalize_content_blocks,
)
from litestar_mcp.mcp.error_mapping import (
    mcp_error_for_prompt_execution,
    mcp_error_for_resource_not_found,
    mcp_error_for_resource_read,
    mcp_error_for_skill_file_unreadable,
    mcp_error_for_skill_not_found,
)
from litestar_mcp.mcp.executor import (
    MCPHandlerResponse,
    MCPToolErrorResult,
    _is_text_media_type,
    blank_http_scope,
    execute_handler,
    execute_handler_response,
    execute_tool,
)
from litestar_mcp.mcp.registry import (
    PromptRegistration,
    Registry,
    _normalize_prompt_result,
    apply_prompt_instructions,
    evaluate_subscription_authorizer,
    is_model_visible_tool_meta,
    render_prompt_entry,
    resolve_descriptor_fields,
    resolve_prompt_description,
    resolve_tool_annotations,
    resolve_tool_output_schema,
    should_include_prompt,
)
from litestar_mcp.mcp.request_state import RequestStateManager, RequestStateRecord, _invalid_continuation
from litestar_mcp.mcp.skills import SKILL_URI_PREFIX, SkillIntegrityError, filter_skills, parse_skill_uri
from litestar_mcp.mcp.tasks import (
    MCPTaskStore,
    PrincipalProxy,
    TaskLookupError,
    TaskRecord,
    ToolTaskCall,
    extract_principal_snapshot,
    rehydrate_security_scope,
)
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_EXTENSION,
    A2UI_MIME_TYPE,
    A2UI_RESERVED_TOOLS,
    A2UI_URI_SCHEME,
    A2UIConfig,
    A2UIReservedToolHandler,
    a2ui_reserved_tool_meta,
    a2ui_reserved_tool_schemas,
    extract_a2ui_renderer_capabilities,
    extract_a2ui_renderer_data_model,
)
from litestar_mcp.utils import (
    classify_resource_uri,
    get_handler_function,
    get_mcp_metadata,
    handler_tags,
    match_uri,
    normalize_task_support,
    render_description,
    should_include_handler,
)
from litestar_mcp.utils.handler_signature import (
    _unwrap_annotated,
    get_advertised_handler_parameters,
    get_typed_tool_parameters,
    resolve_tool_argument_aliases,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from litestar import Litestar
    from litestar.handlers import BaseRouteHandler

    from litestar_mcp.core.jsonrpc import JSONRPCRouter
    from litestar_mcp.mcp.config import MCPConfig
    from litestar_mcp.mcp.registry import ResourceTemplate
    from litestar_mcp.mcp.skills import Skill, SkillCatalog

__all__ = (
    "MCP_PROTOCOL_VERSION",
    "MISSING_REQUIRED_CLIENT_CAPABILITY",
    "SESSION_STORE_NAME",
    "SKILLS_EXTENSION",
    "TASKS_EXTENSION",
    "MCPHandlerService",
    "MCPRequestContext",
    "MCPSession",
    "MCPSessionStore",
    "confirm_tool_call",
    "get_mcp_request_context",
    "get_session_store",
    "resolve_session_store",
)

_logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2026-07-28"
SESSION_STORE_NAME: str = "litestar_mcp_sessions"
"""Default Litestar `StoreRegistry` name used by `MCPSessionStore`."""
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
MISSING_REQUIRED_CLIENT_CAPABILITY = -32021
_MAX_SESSION_ID_LENGTH = 512
_MIN_VISIBLE_ASCII = 0x21
_MAX_VISIBLE_ASCII = 0x7E
_MAX_VALIDATION_DEPTH = 64
_RESERVED_A2UI_TOOL_DESCRIPTIONS: dict[str, str] = {
    "a2ui_action": "Handle an A2UI surface user action event.",
    "a2ui_error": "Handle an A2UI surface client error report.",
    "a2ui_call_function": "Handle an A2UI surface renderer function invocation.",
    "a2ui_function_response": "Handle an A2UI surface agent function response.",
}


class MCPSession(msgspec.Struct, kw_only=True):
    """Persisted state for a pre-`2026-07-28` Streamable HTTP MCP session."""

    session_id: str
    """Opaque visible-ASCII identifier carried in the `Mcp-Session-Id` HTTP header."""
    protocol_version: str
    """Negotiated MCP protocol version string bound to this session."""
    owner_id: str | None = None
    """Optional authenticated owner identifier isolating session access across callers."""
    client_capabilities: dict[str, Any] | None = None
    """Client capabilities dictionary captured during the `initialize` handshake."""
    client_info: dict[str, Any] | None = None
    """Client implementation metadata (`name`, `version`) captured during `initialize`."""
    subscriptions: list[str] = msgspec.field(default_factory=list)
    """Deduplicated resource URIs currently subscribed to by this session."""
    log_level: str | None = None
    """Optional minimum RFC 5424 log severity set via `logging/setLevel`."""


class MCPSessionStore:
    """Litestar `Store`-backed persistence for `Mcp-Session-Id` session records."""

    def __init__(
        self,
        store: "Store",
        *,
        ttl_seconds: "float" = 3600.0,
        max_subscriptions: "int" = 1024,
    ) -> "None":
        if isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            msg = "ttl_seconds must be positive and finite"
            raise ValueError(msg)
        if isinstance(max_subscriptions, bool) or max_subscriptions <= 0:
            msg = "max_subscriptions must be a positive integer"
            raise ValueError(msg)
        self._store = store
        self._ttl_seconds = ttl_seconds
        self._max_subscriptions = max_subscriptions
        self._lock = asyncio.Lock()

    @property
    def ttl_seconds(self) -> "float":
        """Return the configured session TTL in seconds."""
        return self._ttl_seconds

    @property
    def max_subscriptions(self) -> "int":
        """Return the configured maximum subscriptions per session."""
        return self._max_subscriptions

    async def create(
        self,
        *,
        protocol_version: "str",
        owner_id: "str | None",
        client_capabilities: "dict[str, Any] | None" = None,
        client_info: "dict[str, Any] | None" = None,
    ) -> "MCPSession":
        """Create and persist a new owner-scoped MCP session record."""
        session = MCPSession(
            session_id=secrets.token_urlsafe(32),
            protocol_version=protocol_version,
            owner_id=owner_id,
            client_capabilities=copy.deepcopy(client_capabilities) if client_capabilities is not None else None,
            client_info=copy.deepcopy(client_info) if client_info is not None else None,
        )
        await self.save(session)
        return session

    async def get(self, session_id: "str", owner_id: "str | None") -> "MCPSession | None":
        """Retrieve an active session matching `session_id` and `owner_id`, or `None`."""
        session = await self._load(session_id)
        if session is None or session.owner_id != owner_id:
            return None
        return session

    async def save(self, session: "MCPSession") -> "None":
        """Persist `session` under its configured TTL window."""
        await self._store.set(
            self._key(session.session_id),
            encode_json(session),
            expires_in=self._expires_in(),
        )

    async def delete(self, session_id: "str", owner_id: "str | None") -> "bool":
        """Delete a session when it exists and belongs to `owner_id`."""
        async with self._lock:
            session = await self._load(session_id)
            if session is None or session.owner_id != owner_id:
                return False
            await self._store.delete(self._key(session_id))
            return True

    async def add_subscription(
        self,
        session_id: "str",
        owner_id: "str | None",
        uri: "str",
    ) -> "MCPSession | None":
        """Append `uri` to the session's active subscriptions under lock."""

        def _apply(session: "MCPSession") -> "None":
            if uri not in session.subscriptions:
                if len(session.subscriptions) >= self._max_subscriptions:
                    msg = f"Session subscription limit exceeded (max {self._max_subscriptions})"
                    raise ValueError(msg)
                session.subscriptions.append(uri)

        return await self._mutate(session_id, owner_id, _apply)

    async def remove_subscription(
        self,
        session_id: "str",
        owner_id: "str | None",
        uri: "str",
    ) -> "MCPSession | None":
        """Remove `uri` from the session's active subscriptions under lock."""

        def _apply(session: "MCPSession") -> "None":
            if uri in session.subscriptions:
                session.subscriptions = [item for item in session.subscriptions if item != uri]

        return await self._mutate(session_id, owner_id, _apply)

    async def set_log_level(
        self,
        session_id: "str",
        owner_id: "str | None",
        level: "str",
    ) -> "MCPSession | None":
        """Persist the active minimum log severity on the session under lock."""

        def _apply(session: "MCPSession") -> "None":
            session.log_level = level

        return await self._mutate(session_id, owner_id, _apply)

    def _expires_in(self) -> "int":
        return max(1, math.ceil(self._ttl_seconds))

    @staticmethod
    def _key(session_id: "str") -> "str":
        return f"mcp-session:{session_id}"

    @staticmethod
    def _is_valid_session_id(session_id: "str") -> "bool":
        return (
            isinstance(session_id, str)
            and bool(session_id)
            and len(session_id) <= _MAX_SESSION_ID_LENGTH
            and all(_MIN_VISIBLE_ASCII <= ord(ch) <= _MAX_VISIBLE_ASCII for ch in session_id)
        )

    async def _load(self, session_id: "str") -> "MCPSession | None":
        if not self._is_valid_session_id(session_id):
            return None
        raw = await self._store.get(self._key(session_id))
        if raw is None:
            return None
        try:
            return decode_json(raw, target_type=MCPSession)
        except (SerializationException, msgspec.MsgspecError, ValueError, TypeError):
            return None

    async def _mutate(
        self,
        session_id: "str",
        owner_id: "str | None",
        mutator: "Callable[[MCPSession], None]",
    ) -> "MCPSession | None":
        async with self._lock:
            session = await self._load(session_id)
            if session is None or session.owner_id != owner_id:
                return None
            mutator(session)
            await self.save(session)
            return session


def resolve_session_store(app: "Litestar") -> "Store":
    """Resolve the session `Store` from `app.stores` with a `MemoryStore` fallback on `app.state`."""
    try:
        return app.stores.get(SESSION_STORE_NAME)
    except (KeyError, TypeError):
        existing: Any = app.state.get("_mcp_session_store")
        if existing is None:
            existing = MemoryStore()
            app.state["_mcp_session_store"] = existing
        return cast("Store", existing)


def get_session_store(app: "Litestar", config: "MCPConfig") -> "MCPSessionStore":
    """Return the cached `MCPSessionStore` bound to `app.state`."""
    existing: Any = getattr(app.state, "mcp_session_store", None)
    if (
        isinstance(existing, MCPSessionStore)
        and existing.ttl_seconds == config.session_ttl_seconds
        and existing.max_subscriptions == config.max_subscriptions_per_session
    ):
        return existing
    session_store = MCPSessionStore(
        resolve_session_store(app),
        ttl_seconds=config.session_ttl_seconds,
        max_subscriptions=config.max_subscriptions_per_session,
    )
    app.state.mcp_session_store = session_store
    return session_store


@dataclass
class MCPRequestContext:
    """Request context threaded through tool and task execution.

    Authentication lives in Litestar middleware; ``request.user`` and
    ``request.auth`` are the per-request source of truth for tool handlers.
    This struct only carries the scope identifiers used by MCP itself
    (client id, task-owner id, and the live request handle).
    """

    client_id: "str"
    """Identifier of the connected MCP client or transport session."""
    owner_id: "str | None"
    """Authenticated task-owner identifier, or `None` for anonymous callers."""
    request: "Request[Any, Any, Any] | None" = None
    """Inbound Litestar HTTP `Request`, or `None` for stdio/background invocations."""
    protocol_version: "str" = MCP_PROTOCOL_VERSION
    """Negotiated MCP protocol version string for the current request."""
    client_capabilities: "dict[str, Any] | None" = None
    """Client capabilities dictionary advertised during initialization or via request `_meta`."""
    client_info: "dict[str, Any] | None" = None
    """Client implementation metadata (`name`, `version`) supplied by the caller."""
    input_responses: "dict[str, Any] | None" = None
    """Multi-round-trip input responses supplied by the client for an interactive tool call."""
    request_state: "str | None" = None
    """Application state for a verified tool continuation, or raw round-tripped state without protection."""
    progress_token: "str | int | None" = None
    """Optional progress correlation token extracted from request `_meta.progressToken`."""
    progress_reporter: "Callable[[dict[str, Any]], Awaitable[None]] | None" = None
    """Optional async callback used to emit `notifications/progress` frames for this request."""
    ui_capabilities: "dict[str, Any] | None" = None
    """Negotiated SEP-1865 MCP Apps UI client capabilities extracted from `client_capabilities`."""
    session_id: "str | None" = None
    """Active `Mcp-Session-Id` identifier associated with the request, if any."""
    log_level: "str | None" = None
    """Optional minimum RFC 5424 log severity threshold enforced by `log()` for this execution."""
    log_reporter: "Callable[[str, Any, str | None], Awaitable[None]] | None" = None
    """Optional async callback used to emit `notifications/message` entries for this execution."""
    log_level_resolver: "Callable[[], Awaitable[str | None]] | Callable[[], str | None] | None" = None
    """Optional resolver returning the latest live RFC 5424 severity threshold for long-running executions."""
    meta: "Mapping[str, Any] | None" = None
    """Read-only snapshot of client-supplied `tools/call` metadata for the current request."""
    a2ui_capabilities: "dict[str, Any] | None" = None
    """Negotiated A2UI v1.0 renderer capabilities extracted in spec precedence order."""
    a2ui_data_model: "dict[str, Any] | None" = None
    """Synchronized A2UI surface data model extracted from `params._meta["org.a2ui/rendererDataModel"]`."""
    _confirmation_available: bool = False
    _confirmed_action: str | None = None

    def __post_init__(self) -> "None":
        if self.ui_capabilities is None and isinstance(self.client_capabilities, Mapping):
            extensions: Any = self.client_capabilities.get("extensions")
            if isinstance(extensions, Mapping):
                ui_caps: Any = extensions.get(UI_EXTENSION)
                if isinstance(ui_caps, Mapping):
                    self.ui_capabilities = copy.deepcopy(dict(ui_caps))
        if self.a2ui_capabilities is None:
            self.a2ui_capabilities = extract_a2ui_renderer_capabilities(
                meta=self.meta,
                client_capabilities=self.client_capabilities,
            )
        if self.a2ui_data_model is None and self.meta is not None:
            self.a2ui_data_model = extract_a2ui_renderer_data_model(self.meta)

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        """Report progress correlated to the request's supplied progress token."""
        if self.progress_token is None or self.progress_reporter is None:
            msg = "This request did not supply a progress token"
            raise RuntimeError(msg)
        params: dict[str, Any] = {"progressToken": self.progress_token, "progress": progress}
        if total is not None:
            params["total"] = total
        if message is not None:
            params["message"] = message
        await self.progress_reporter(params)

    async def log(self, level: "str", data: "Any", logger: "str | None" = None) -> "None":
        """Emit a structured RFC 5424 MCP log notification gated by the active severity threshold."""
        validate_log_level(level)
        effective_level = self.log_level
        if self.log_level_resolver is not None:
            resolved = self.log_level_resolver()
            effective_level = await resolved if inspect.isawaitable(resolved) else resolved
        if effective_level is not None and not log_level_allows(level, effective_level):
            return
        if self.log_reporter is None:
            return
        await self.log_reporter(level, data, logger)


_request_context: contextvars.ContextVar[MCPRequestContext | None] = contextvars.ContextVar(
    "litestar_mcp_request_context", default=None
)


_MISSING = object()
_T = TypeVar("_T")


@overload
def get_mcp_request_context() -> "MCPRequestContext": ...


@overload
def get_mcp_request_context(default: "_T") -> "MCPRequestContext | _T": ...


def get_mcp_request_context(default: "Any" = _MISSING) -> "Any":
    """Return the context for the currently executing MCP handler, or ``default`` if supplied."""
    context = _request_context.get()
    if context is not None:
        return context
    if default is not _MISSING:
        return default
    msg = "No MCP request is currently executing"
    raise RuntimeError(msg)


def confirm_tool_call(message: str, *, confirmation_id: str) -> MCPInputRequiredResult | None:
    """Request explicit approval for one action before performing its side effects."""
    if not confirmation_id.strip():
        msg = "confirmation_id must identify an action"
        raise ValueError(msg)
    context = get_mcp_request_context()
    if context._confirmed_action == confirmation_id:  # noqa: SLF001
        return None
    if context._confirmed_action is not None:  # noqa: SLF001
        raise _invalid_continuation()
    if not context._confirmation_available:  # noqa: SLF001
        msg = "Tool confirmation requires protected inline tool state or an approved pre-start round"
        raise RuntimeError(msg)
    elicitation = (context.client_capabilities or {}).get("elicitation")
    if not isinstance(elicitation, Mapping) or (elicitation and not isinstance(elicitation.get("form"), Mapping)):
        raise JSONRPCErrorException(
            JSONRPCError(
                code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                message="Tool confirmation requires elicitation",
                data={"requiredCapabilities": {"elicitation": {"form": {}}}},
            )
        )
    return _ConfirmationRequired(
        confirmation_id=confirmation_id,
        input_requests={
            "confirmation": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": message,
                    "requestedSchema": {
                        "type": "object",
                        "properties": {"confirm": {"type": "boolean"}},
                        "required": ["confirm"],
                    },
                },
            },
        },
    )


def _paginate_list(items: "list[_T]", params: "dict[str, Any]", page_size: "int") -> "tuple[list[_T], str | None]":
    """Slice ``items`` by the opaque cursor in ``params`` and return ``(page, next_cursor)``."""
    cursor = params.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise JSONRPCErrorException(
            JSONRPCError(code=INVALID_PARAMS, message="The 'cursor' parameter must be a string")
        )
    try:
        offset = decode_cursor(cursor) if cursor else 0
    except ValueError as exc:
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
    page = items[offset : offset + page_size]
    next_cursor = encode_cursor(offset + page_size) if offset + page_size < len(items) else None
    return page, next_cursor


def _serialize_tool_content(value: "Any") -> "str":
    if isinstance(value, str):
        return value
    return encode_json(value).decode("utf-8")


def _explicit_resource_mime_type(handler: "BaseRouteHandler", config: "MCPConfig") -> "str | None":
    """Return explicitly configured MCP resource MIME metadata from handler opt or decorator metadata."""
    opt = getattr(handler, "opt", None) or {}
    opt_mime_type = opt.get(config.opt_keys.resource_mime_type)
    if isinstance(opt_mime_type, str) and opt_mime_type:
        return opt_mime_type
    fn = get_handler_function(handler)
    metadata = get_mcp_metadata(handler, kind="resource") or get_mcp_metadata(fn, kind="resource") or {}
    metadata_mime_type = metadata.get("mime_type")
    if isinstance(metadata_mime_type, str) and metadata_mime_type:
        return metadata_mime_type
    return None


def _handler_media_type(handler: "BaseRouteHandler") -> "str | None":
    """Return the normalized string value of a route handler's declared or inferred `media_type`."""
    media_type = getattr(handler, "media_type", None)
    handler_media_type = getattr(media_type, "value", media_type)
    if isinstance(handler_media_type, str) and handler_media_type:
        return handler_media_type
    return None


def _apply_descriptor_fields(
    entry: "dict[str, Any]",
    *,
    title: "str | None",
    icons: "list[dict[str, Any]] | None",
    meta: "dict[str, Any] | None",
) -> "None":
    """Attach non-empty `title`, `icons`, and `_meta` fields onto an MCP wire descriptor."""
    if title is not None:
        entry["title"] = title
    if icons is not None:
        entry["icons"] = icons
    if meta is not None:
        entry["_meta"] = meta


def _resource_mime_type(
    handler: "BaseRouteHandler",
    config: "MCPConfig",
    *,
    uri: "str | None" = None,
) -> "str":
    """Resolve resource MIME metadata.

    Precedence: the `resource_mime_type` opt key, decorator `mime_type`
    metadata, `application/a2ui+json` for `a2ui://` URIs, then the route
    handler's own `media_type` (so `@get(..., media_type="application/pdf")`
    needs no MCP-specific override).
    """
    explicit = _explicit_resource_mime_type(handler, config)
    if explicit is not None:
        return explicit
    if uri is not None and uri.lower().startswith(A2UI_URI_SCHEME):
        return A2UI_MIME_TYPE
    handler_media_type = _handler_media_type(handler)
    if handler_media_type:
        return handler_media_type
    return "application/json"


def _resource_uri(name: "str", handler: "BaseRouteHandler", config: "MCPConfig") -> "str":
    """Resolve a resource's concrete URI override."""
    opt = getattr(handler, "opt", None) or {}
    configured_uri = opt.get(config.opt_keys.resource_uri)
    if isinstance(configured_uri, str) and configured_uri:
        return configured_uri
    fn = get_handler_function(handler)
    metadata = get_mcp_metadata(handler, kind="resource") or get_mcp_metadata(fn, kind="resource") or {}
    metadata_uri = metadata.get("resource_uri")
    if isinstance(metadata_uri, str) and metadata_uri:
        return metadata_uri
    opt_template = opt.get(config.opt_keys.resource_template)
    if isinstance(opt_template, str) and opt_template:
        with contextlib.suppress(ValueError):
            static_uri, _ = classify_resource_uri(uri_template=opt_template)
            if static_uri is not None:
                return static_uri
    return f"litestar://{name}"


def _without_undefined_values(value: "Any") -> "Any":
    """Remove Litestar OpenAPI undefined sentinels before JSON encoding."""
    if isinstance(value, dict):
        return {key: _without_undefined_values(item) for key, item in value.items() if type(item) is not object}
    if isinstance(value, list):
        return [_without_undefined_values(item) for item in value if type(item) is not object]
    return value


def _resource_content_from_bytes(
    uri: "str", body: "bytes", *, mime_type: "str", max_blob_bytes: "int | None"
) -> "dict[str, Any]":
    """Build one MCP ResourceContents object from raw bytes."""
    content: dict[str, Any] = {"uri": uri, "mimeType": mime_type}
    if _is_text_media_type(mime_type):
        try:
            content["text"] = body.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            return content
    enforce_blob_size(len(body), max_blob_bytes=max_blob_bytes)
    content["blob"] = base64.b64encode(body).decode("ascii")
    return content


def _resource_content_from_response(
    uri: "str",
    response: "MCPHandlerResponse",
    *,
    fallback_mime_type: "str",
    explicit_mime_type: "str | None" = None,
    handler_media_type: "str | None" = None,
    max_blob_bytes: "int | None",
) -> "dict[str, Any]":
    """Build one MCP ResourceContents object from a captured handler response."""
    resolved_mime_type = response.media_type or fallback_mime_type
    if (
        explicit_mime_type
        and not response.explicit_response_media_type
        and (
            not response.media_type
            or (response.media_type == "text/plain" and handler_media_type in {None, "text/plain"})
            or (response.media_type == "application/json" and _is_text_media_type(explicit_mime_type))
            or (
                response.media_type == "application/octet-stream"
                and handler_media_type in {None, "application/octet-stream"}
                and _is_text_media_type(explicit_mime_type)
            )
        )
    ):
        resolved_mime_type = explicit_mime_type
    if (
        ";" in fallback_mime_type
        and ";" not in resolved_mime_type
        and resolved_mime_type.lower() == fallback_mime_type.split(";", 1)[0].strip().lower()
    ):
        resolved_mime_type = fallback_mime_type
    return _resource_content_from_bytes(uri, response.body, mime_type=resolved_mime_type, max_blob_bytes=max_blob_bytes)


def _looks_like_tool_content(value: "Any") -> "bool":
    """Return whether a plain handler result is an explicit MCP content block."""
    if isinstance(value, (MCPBlobResource, MCPResourceLink)):
        return True
    if is_content_block(value):
        return True
    if isinstance(value, (list, tuple)) and value:
        return all(isinstance(item, (MCPBlobResource, MCPResourceLink)) or is_content_block(item) for item in value)
    return False


def _non_object_output_error(value: "Any") -> "dict[str, Any]":
    """Build an `isError: True` MCP tool result for a non-object value returned against an object `outputSchema`."""
    return {
        "content": [
            {
                "type": "text",
                "text": _serialize_tool_content(
                    {
                        "error": (
                            "Tool output does not match declared object outputSchema: "
                            f"expected object, got {type(value).__name__}"
                        )
                    }
                ),
            }
        ],
        "isError": True,
    }


def _build_tool_result(
    value: "Any",
    *,
    is_error: "bool",
    max_blob_bytes: "int | None" = None,
    output_schema: "dict[str, Any] | None" = None,
) -> "dict[str, Any]":
    try:
        if isinstance(value, MCPInputRequiredResult):
            return value.to_result()
        if isinstance(value, MCPToolResult):
            result = value.to_result(max_blob_bytes=max_blob_bytes)
            result["isError"] = bool(is_error or result.get("isError", False))
            if (
                not result["isError"]
                and output_schema is not None
                and output_schema.get("type") == "object"
                and "structuredContent" in result
                and not isinstance(result["structuredContent"], dict)
            ):
                result = _non_object_output_error(result["structuredContent"])
        elif not is_error and output_schema is not None and output_schema.get("type") == "object":
            result = (
                {
                    "content": [{"type": "text", "text": _serialize_tool_content(value)}],
                    "structuredContent": value,
                    "isError": False,
                }
                if isinstance(value, dict)
                else _non_object_output_error(value)
            )
        elif _looks_like_tool_content(value):
            result = {
                "content": normalize_content_blocks(value, max_blob_bytes=max_blob_bytes),
                "isError": is_error,
            }
        elif not is_error and isinstance(value, dict):
            result = {
                "content": [{"type": "text", "text": _serialize_tool_content(value)}],
                "structuredContent": value,
                "isError": False,
            }
        else:
            result = {
                "content": [{"type": "text", "text": _serialize_tool_content(value)}],
                "isError": is_error,
            }
    except (TypeError, ValueError) as exc:
        result = {
            "content": [{"type": "text", "text": _serialize_tool_content({"error": str(exc)})}],
            "isError": True,
        }
    return result


def _to_pointer(name: "str", msgspec_path: "str") -> "str":
    """Turn ``name`` + ``$.age.limit`` into ``/arguments/age/limit``.

    Stop before msgspec's ``[...]`` placeholder, which omits the actual
    dictionary key, so the pointer targets the containing object.
    """
    suffix = msgspec_path.removeprefix("$").partition("[...]")[0]
    suffix = re.sub(r"\[(\d+)\]", r".\1", suffix)
    parts = ["arguments", name]
    parts.extend(part for part in suffix.split(".") if part)
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)


def _split_msgspec_error(exc: "Exception") -> "tuple[str, str]":
    """Split a ``msgspec.ValidationError`` string into (reason, path)."""
    text = str(exc)
    marker = " - at `"
    if marker in text and text.endswith("`"):
        reason, _, tail = text.rpartition(marker)
        path = tail[:-1]
        return reason, path
    return text, ""


def _resolve_annotated_types(handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Return ``{param_name: annotated_type}`` from the original handler function."""
    fn = get_handler_function(handler)
    try:
        return get_type_hints(fn, include_extras=True)
    except Exception:  # noqa: BLE001
        return {}


_JSON_SCHEMA_SIMPLE_TYPES: dict[str, type[Any]] = {
    "string": str,
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _matches_json_schema_type(value: "Any", expected: "str") -> "bool":
    simple = _JSON_SCHEMA_SIMPLE_TYPES.get(expected)
    if simple is not None:
        return isinstance(value, simple)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return _is_json_number(value)
    return value is None if expected == "null" else True


def _json_value_equals(left: "Any", right: "Any") -> "bool":
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return bool(left == right)


def _is_json_number(value: "Any") -> "TypeGuard[int | float]":
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_number_constraints(
    value: "int | float",
    schema: "Mapping[str, Any]",
    *,
    pointer: "str",
    errors: "list[dict[str, str]]",
) -> "None":
    minimum = schema.get("minimum")
    if _is_json_number(minimum) and value < minimum:
        errors.append({"path": pointer, "message": f"Must be >= {minimum}"})
    maximum = schema.get("maximum")
    if _is_json_number(maximum) and value > maximum:
        errors.append({"path": pointer, "message": f"Must be <= {maximum}"})
    exclusive_min = schema.get("exclusiveMinimum")
    if _is_json_number(exclusive_min) and value <= exclusive_min:
        errors.append({"path": pointer, "message": f"Must be > {exclusive_min}"})
    exclusive_max = schema.get("exclusiveMaximum")
    if _is_json_number(exclusive_max) and value >= exclusive_max:
        errors.append({"path": pointer, "message": f"Must be < {exclusive_max}"})
    multiple_of = schema.get("multipleOf")
    if _is_json_number(multiple_of) and multiple_of > 0:
        try:
            remainder = Decimal(str(value)) % Decimal(str(multiple_of))
        except InvalidOperation:
            remainder = Decimal(1)
        if remainder != 0:
            errors.append({"path": pointer, "message": f"Must be a multiple of {multiple_of}"})


def _validate_string_constraints(
    value: "str",
    schema: "Mapping[str, Any]",
    *,
    pointer: "str",
    errors: "list[dict[str, str]]",
) -> "None":
    min_length = schema.get("minLength")
    if isinstance(min_length, int) and not isinstance(min_length, bool) and len(value) < min_length:
        errors.append({"path": pointer, "message": f"Length must be >= {min_length}"})
    max_length = schema.get("maxLength")
    if isinstance(max_length, int) and not isinstance(max_length, bool) and len(value) > max_length:
        errors.append({"path": pointer, "message": f"Length must be <= {max_length}"})
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            matched = re.search(pattern, value) is not None
        except re.error:
            matched = True
        if not matched:
            errors.append({"path": pointer, "message": f"Must match pattern {pattern!r}"})


def _canonical_json_value(value: "Any") -> "Any":
    """Normalize dicts/lists/numbers so structurally equal JSON values encode to identical bytes."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer() and math.isfinite(value):
        return int(value)
    if isinstance(value, dict):
        return {str(k): _canonical_json_value(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, list):
        return [_canonical_json_value(item) for item in value]
    return value


def _has_duplicate_json_items(items: "list[Any]") -> "bool":
    """Return whether `items` contains duplicate JSON values distinguishing `bool` from `int`."""
    seen_scalars: set[tuple[str, Any]] = set()
    seen_complex: set[bytes] = set()
    for item in items:
        if item is None:
            key: tuple[str, Any] = ("null", None)
        elif isinstance(item, bool):
            key = ("bool", item)
        elif isinstance(item, str):
            key = ("str", item)
        elif isinstance(item, (int, float)):
            key = ("num", item) if math.isfinite(item) else ("nonfinite", str(item))
        else:
            encoded = encode_json(_canonical_json_value(item))
            if encoded in seen_complex:
                return True
            seen_complex.add(encoded)
            continue
        if key in seen_scalars:
            return True
        seen_scalars.add(key)
    return False


def _validate_json_schema_node(
    value: "Any",
    schema: "Mapping[str, Any]",
    *,
    defs: "Mapping[str, Any]",
    pointer: "str",
    errors: "list[dict[str, str]]",
    visited_refs: "frozenset[str]" = frozenset(),
    depth: "int" = 0,
) -> "None":
    if depth > _MAX_VALIDATION_DEPTH:
        return
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/") and ref not in visited_refs:
        target = defs.get(ref[len("#/$defs/") :])
        if isinstance(target, Mapping):
            before_count = len(errors)
            _validate_json_schema_node(
                value,
                target,
                defs=defs,
                pointer=pointer,
                errors=errors,
                visited_refs=visited_refs | {ref},
                depth=depth + 1,
            )
            if len(errors) > before_count or len(schema) == 1:
                return

    if "const" in schema and not _json_value_equals(value, schema["const"]):
        errors.append({"path": pointer, "message": f"Expected {schema['const']!r}"})
        return

    enum_values = schema.get("enum")
    if isinstance(enum_values, list) and not any(_json_value_equals(value, candidate) for candidate in enum_values):
        errors.append({"path": pointer, "message": f"Expected one of {enum_values!r}"})
        return

    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for subschema in all_of:
            if isinstance(subschema, Mapping):
                _validate_json_schema_node(
                    value,
                    subschema,
                    defs=defs,
                    pointer=pointer,
                    errors=errors,
                    visited_refs=visited_refs,
                    depth=depth + 1,
                )

    for combinator in ("anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list) and branches:
            branch_errors_list: list[list[dict[str, str]]] = []
            matched = 0
            for branch in branches:
                if not isinstance(branch, Mapping):
                    continue
                branch_errors: list[dict[str, str]] = []
                _validate_json_schema_node(
                    value,
                    branch,
                    defs=defs,
                    pointer=pointer,
                    errors=branch_errors,
                    visited_refs=visited_refs,
                    depth=depth + 1,
                )
                if not branch_errors:
                    matched += 1
                branch_errors_list.append(branch_errors)
            if (combinator == "anyOf" and matched == 0) or (combinator == "oneOf" and matched != 1):
                if matched == 0 and branch_errors_list and branch_errors_list[0]:
                    errors.extend(branch_errors_list[0])
                else:
                    errors.append({"path": pointer, "message": f"Value does not match `{combinator}` schema"})
                return

    schema_type = schema.get("type")
    expected_types: list[str] = []
    if isinstance(schema_type, str):
        expected_types = [schema_type]
    elif isinstance(schema_type, list):
        expected_types = [t for t in schema_type if isinstance(t, str)]

    if expected_types and not any(_matches_json_schema_type(value, t) for t in expected_types):
        label = " | ".join(expected_types)
        errors.append({"path": pointer, "message": f"Expected `{label}`, got `{type(value).__name__}`"})
        return

    if _is_json_number(value):
        _validate_number_constraints(value, schema, pointer=pointer, errors=errors)
    elif isinstance(value, str):
        _validate_string_constraints(value, schema, pointer=pointer, errors=errors)
    elif isinstance(value, dict):
        min_props = schema.get("minProperties")
        if isinstance(min_props, int) and not isinstance(min_props, bool) and len(value) < min_props:
            errors.append({"path": pointer, "message": f"Object must contain at least {min_props} properties"})
        max_props = schema.get("maxProperties")
        if isinstance(max_props, int) and not isinstance(max_props, bool) and len(value) > max_props:
            errors.append({"path": pointer, "message": f"Object must contain at most {max_props} properties"})
        props_raw = schema.get("properties")
        props = props_raw if isinstance(props_raw, Mapping) else {}
        req_raw = schema.get("required")
        if isinstance(req_raw, list):
            for req_key in req_raw:
                if isinstance(req_key, str) and req_key not in value:
                    child_ptr = f"{pointer}/{req_key}" if pointer != "/arguments" else _to_pointer(req_key, "")
                    errors.append({"path": child_ptr, "message": "Missing required argument"})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append({"path": pointer, "message": f"Unexpected argument: {key}"})
        for key, item_val in value.items():
            prop_schema = props.get(key)
            if isinstance(prop_schema, Mapping):
                child_ptr = f"{pointer}/{key}" if pointer != "/arguments" else _to_pointer(key, "")
                _validate_json_schema_node(
                    item_val,
                    prop_schema,
                    defs=defs,
                    pointer=child_ptr,
                    errors=errors,
                    visited_refs=frozenset(),
                    depth=depth + 1,
                )
    elif isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and not isinstance(min_items, bool) and len(value) < min_items:
            errors.append({"path": pointer, "message": f"Array must contain at least {min_items} items"})
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and not isinstance(max_items, bool) and len(value) > max_items:
            errors.append({"path": pointer, "message": f"Array must contain at most {max_items} items"})
        if schema.get("uniqueItems") is True and _has_duplicate_json_items(value):
            errors.append({"path": pointer, "message": "Array items must be unique"})
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            for idx, item in enumerate(value):
                _validate_json_schema_node(
                    item,
                    items_schema,
                    defs=defs,
                    pointer=f"{pointer}/{idx}",
                    errors=errors,
                    visited_refs=frozenset(),
                    depth=depth + 1,
                )


def _validate_typed_tool_constraints(
    value: "Any",
    annotation: "Any",
    *,
    default: "Any" = inspect.Parameter.empty,
    pointer: "str",
    errors: "list[dict[str, str]]",
) -> "None":
    _, metas = _unwrap_annotated(annotation)
    if not metas:
        return
    if (
        any(getattr(meta, "const", False) for meta in metas)
        and default is not inspect.Parameter.empty
        and not _json_value_equals(value, default)
    ):
        errors.append({"path": pointer, "message": f"Value must equal {default!r}"})
        return
    constraints: dict[str, Any] = {}
    _apply_annotation_metas(constraints, metas)
    if isinstance(value, str):
        _validate_string_constraints(value, constraints, pointer=pointer, errors=errors)
    elif _is_json_number(value):
        _validate_number_constraints(value, constraints, pointer=pointer, errors=errors)
    elif isinstance(value, (list, tuple, set, frozenset, dict, bytes)):
        minimum = constraints.get("minLength")
        maximum = constraints.get("maxLength")
        for meta in metas:
            min_items = getattr(meta, "min_items", None)
            if min_items is not None:
                minimum = min_items
            max_items = getattr(meta, "max_items", None)
            if max_items is not None:
                maximum = max_items
        if isinstance(minimum, int) and not isinstance(minimum, bool) and len(value) < minimum:
            errors.append({"path": pointer, "message": f"Length must be >= {minimum}"})
        if isinstance(maximum, int) and not isinstance(maximum, bool) and len(value) > maximum:
            errors.append({"path": pointer, "message": f"Length must be <= {maximum}"})


def _validate_tool_arguments(handler: "BaseRouteHandler", tool_args: "dict[str, Any]") -> "list[dict[str, str]]":
    """Validate ``tool_args`` against the handler's Litestar signature or raw `input_schema`.

    Path parameters are excluded since Litestar extracts them directly from
    path variables; remaining scalars are matched against the handler's
    non-DI signature fields. When the handler has a ``data`` parameter,
    unrecognized scalar tool arguments are treated as members of the data
    struct and validated by converting them to that struct type.

    Returns a list of ``{"path": <json-pointer>, "message": <reason>}`` dicts,
    sorted by path for deterministic output.
    """
    if (getattr(handler, "opt", None) or {}).get("_mcp_raw_tool_args"):
        fn = get_handler_function(handler)
        metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
        raw_schema = metadata.get("input_schema")
        if isinstance(raw_schema, Mapping):
            raw_defs = raw_schema.get("$defs")
            defs: Mapping[str, Any] = raw_defs if isinstance(raw_defs, Mapping) else {}
            schema_errors: list[dict[str, str]] = []
            _validate_json_schema_node(
                tool_args,
                raw_schema,
                defs=defs,
                pointer="/arguments",
                errors=schema_errors,
            )
            return sorted(schema_errors, key=lambda entry: (entry["path"], entry["message"]))
        return []

    advertised_params = get_advertised_handler_parameters(handler)
    if get_typed_tool_parameters(handler) is not None:
        resolved_args, consumed, _ = resolve_tool_argument_aliases(tool_args, advertised_params, typed_tool=True)
        typed_errors = [
            {"path": "/arguments", "message": f"Unexpected argument: {name}"} for name in tool_args.keys() - consumed
        ]
        for parameter in advertised_params:
            wire_name = parameter.wire_name
            if wire_name in resolved_args:
                try:
                    converted = msgspec.convert(resolved_args[wire_name], parameter.annotation, strict=False)
                except msgspec.ValidationError as exc:
                    reason, path = _split_msgspec_error(exc)
                    if not reason.startswith(("Expected ", "Object missing required field ")):
                        reason = "Value does not match the declared type"
                    typed_errors.append({"path": _to_pointer(wire_name, path), "message": reason})
                except TypeError:
                    continue
                else:
                    _validate_typed_tool_constraints(
                        converted,
                        parameter.annotation,
                        default=parameter.default,
                        pointer=_to_pointer(wire_name, ""),
                        errors=typed_errors,
                    )
            elif parameter.required:
                typed_errors.append({"path": _to_pointer(wire_name, ""), "message": "Missing required argument"})
        unique_errors = list({(entry["path"], entry["message"]): entry for entry in typed_errors}.values())
        return sorted(unique_errors, key=lambda entry: (entry["path"], entry["message"]))

    resolved_args, consumed, _ = resolve_tool_argument_aliases(tool_args, advertised_params)
    normalized_args = {key: value for key, value in tool_args.items() if key not in consumed}
    normalized_args.update(
        {
            parameter.python_name: resolved_args[parameter.wire_name]
            for parameter in advertised_params
            if parameter.wire_name in resolved_args
        }
    )
    tool_args = normalized_args

    try:
        declared_by_name = dict(handler.parsed_fn_signature.parameters)
    except Exception:  # noqa: BLE001
        return []

    advertised_by_name = {param.python_name: param for param in advertised_params}
    annotated_types = _resolve_annotated_types(handler)
    errors: list[dict[str, str]] = []

    data_field = declared_by_name.get("data")
    data_type = annotated_types.get("data") if data_field is not None else None
    recognized_scalar_names = set(advertised_by_name)

    if data_type is not None:
        has_explicit_data = "data" in tool_args
        data_payload = (
            tool_args["data"]
            if has_explicit_data
            else {k: v for k, v in tool_args.items() if k not in recognized_scalar_names}
        )
        if has_explicit_data or data_payload:
            try:
                msgspec.convert(data_payload, data_type, strict=False)
            except msgspec.ValidationError as exc:
                reason, path = _split_msgspec_error(exc)
                errors.append({"path": _to_pointer("data", path), "message": reason})
            except TypeError:
                pass

    for name, parameter in advertised_by_name.items():
        if name in tool_args:
            continue
        if name == "data" and data_type is not None:
            data_member_names = set(tool_args) - recognized_scalar_names
            if data_member_names:
                continue
        if parameter.required:
            errors.append({"path": _to_pointer(parameter.wire_name, ""), "message": "Missing required argument"})

    for name, value in tool_args.items():
        if name == "data" and data_type is not None:
            continue
        if name not in recognized_scalar_names:
            if data_type is not None:
                continue
            errors.append({"path": "/arguments", "message": f"Unexpected argument: {name}"})
            continue
        declared = declared_by_name.get(name)
        if declared is not None:
            default_annotation = getattr(declared, "annotation", Any)
        else:
            raw = getattr(advertised_by_name[name], "annotation", Any)
            inner, _ = _unwrap_annotated(raw)
            default_annotation = inner
        convert_type = annotated_types.get(name, default_annotation)
        try:
            msgspec.convert(value, convert_type, strict=False)
        except msgspec.ValidationError as exc:
            reason, path = _split_msgspec_error(exc)
            wire_name = advertised_by_name[name].wire_name
            errors.append({"path": _to_pointer(wire_name, path), "message": reason})
        except TypeError:
            continue

    return sorted(errors, key=lambda entry: (entry["path"], entry["message"]))


class MCPHandlerService:
    """Service class encapsulating the MCP JSON-RPC business logic."""

    def __init__(
        self,
        config: "MCPConfig",
        discovered_tools: "dict[str, BaseRouteHandler]",
        discovered_resources: "dict[str, BaseRouteHandler]",
        discovered_prompts: "dict[str, PromptRegistration]",
        app_ref: "Litestar",
        registry: "Registry | None",
        task_store: "MCPTaskStore | None" = None,
        skill_catalog: "SkillCatalog | None" = None,
    ) -> "None":
        self.config = config
        self.discovered_tools = discovered_tools
        self.discovered_resources = discovered_resources
        self.discovered_prompts = discovered_prompts
        self.app_ref = app_ref
        self.registry = registry
        self.task_store = task_store
        self.task_config = config.task_config
        self.skill_catalog = skill_catalog
        self.request_state: RequestStateManager | None = None
        if config.tool_request_state is not None:
            cache = getattr(app_ref.state, "mcp_tool_request_states", None)
            if not isinstance(cache, dict):
                cache = {}
                app_ref.state.mcp_tool_request_states = cache
            cache_key = id(config)
            entry = cache.get(cache_key)
            manager: RequestStateManager | None = None
            if isinstance(entry, tuple):
                config_ref, candidate = entry
                if (
                    config_ref() is config
                    and isinstance(candidate, RequestStateManager)
                    and candidate.config == config.tool_request_state
                ):
                    manager = candidate
            if manager is None:
                manager = RequestStateManager(config.tool_request_state)
                cache[cache_key] = (weakref.ref(config), manager)
                weakref.finalize(config, cache.pop, cache_key, None)
            self.request_state = manager

    @staticmethod
    def register_routes(
        router: "JSONRPCRouter",
        service_factory: "Callable[[], MCPHandlerService]",
        *,
        task_enabled: "bool",
        skill_catalog: "SkillCatalog | None",
        logging_enabled: "bool" = True,
    ) -> "None":
        """Register supported MCP JSON-RPC methods onto `router`."""
        router.register("server/discover", lambda params, ctx: service_factory().server_discover(params, ctx))
        router.register("initialize", lambda params, ctx: service_factory().initialize(params, ctx))
        router.register("ping", lambda params, ctx: service_factory().ping(params, ctx))
        router.register(
            "notifications/initialized",
            lambda params, ctx: service_factory().notifications_initialized(params, ctx),
        )
        router.register("tools/list", lambda params, ctx: service_factory().tools_list(params, ctx))
        router.register("tools/call", lambda params, ctx: service_factory().tools_call(params, ctx))
        router.register("resources/list", lambda params, ctx: service_factory().resources_list(params, ctx))
        router.register(
            "resources/templates/list",
            lambda params, ctx: service_factory().resources_templates_list(params, ctx),
        )
        router.register("resources/read", lambda params, ctx: service_factory().resources_read(params, ctx))
        router.register(
            "resources/subscribe",
            lambda params, ctx: service_factory().resources_subscribe(params, ctx),
        )
        router.register(
            "resources/unsubscribe",
            lambda params, ctx: service_factory().resources_unsubscribe(params, ctx),
        )
        if logging_enabled:
            router.register(
                "logging/setLevel",
                lambda params, ctx: service_factory().logging_set_level(params, ctx),
            )
        router.register("completion/complete", lambda params, ctx: service_factory().completion_complete(params, ctx))
        router.register("prompts/list", lambda params, ctx: service_factory().prompts_list(params, ctx))
        router.register("prompts/get", lambda params, ctx: service_factory().prompts_get(params, ctx))
        if task_enabled:
            router.register("tasks/get", lambda params, ctx: service_factory().tasks_get(params, ctx))
            router.register("tasks/update", lambda params, ctx: service_factory().tasks_update(params, ctx))
            router.register("tasks/cancel", lambda params, ctx: service_factory().tasks_cancel(params, ctx))
        if skill_catalog is not None:
            router.register("skills/list", lambda params, ctx: service_factory().skills_list(params, ctx))
            router.register("skills/get", lambda params, ctx: service_factory().skills_get(params, ctx))
            if skill_catalog.directory_read:
                router.register(
                    "resources/directory/read",
                    lambda params, ctx: service_factory().resources_directory_read(params, ctx),
                )

    async def _execute_tool_call(
        self,
        tool_name: "str",
        handler: "BaseRouteHandler",
        tool_args: "dict[str, Any]",
        context: "MCPRequestContext",
        *,
        seal_state: bool = False,
    ) -> "dict[str, Any]":
        fn = get_handler_function(handler)
        metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
        output_schema = self._resolve_tool_output_schema(handler, metadata)

        validation_errors = _validate_tool_arguments(handler, tool_args)
        if validation_errors:
            return _build_tool_result(
                {"error": "Invalid tool arguments", "errors": validation_errors},
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
                output_schema=output_schema,
            )

        state_manager = self.request_state if seal_state else None
        binding = state_manager.bind(context, tool_name, tool_args) if state_manager is not None else None
        context._confirmation_available = state_manager is not None  # noqa: SLF001
        try:
            token = _request_context.set(context)
            try:
                result = await execute_tool(
                    handler,
                    self.app_ref,
                    tool_args,
                    request=context.request,
                    config=self.config,
                    tool_name=tool_name,
                )
            finally:
                _request_context.reset(token)
        except MCPToolErrorResult as err:
            return _build_tool_result(
                err.content,
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
                output_schema=output_schema,
            )
        except JSONRPCErrorException:
            raise
        except Exception as exc:  # noqa: BLE001
            return _build_tool_result(
                {"error": str(exc)},
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
                output_schema=output_schema,
            )

        if state_manager is not None and isinstance(result, MCPInputRequiredResult):
            return await state_manager.issue(
                RequestStateRecord(
                    expires_at=time.time() + state_manager.config.ttl_seconds,
                    state=result.request_state,
                    requests=copy.deepcopy(result.input_requests or {}),
                    confirmation_id=result.confirmation_id if isinstance(result, _ConfirmationRequired) else None,
                ),
                binding,
            )
        built = _build_tool_result(
            result,
            is_error=False,
            max_blob_bytes=self.config.max_blob_bytes,
            output_schema=output_schema,
        )
        _, _, tool_meta = resolve_descriptor_fields(
            handler,
            kind="tool",
            opt_keys=self.config.opt_keys,
            metadata=metadata,
        )
        a2ui_meta = tool_meta.get(A2UI_EXTENSION) if isinstance(tool_meta, Mapping) else None
        surface_id = a2ui_meta.get("structuredContentSurfaceId") if isinstance(a2ui_meta, Mapping) else None
        if isinstance(surface_id, str) and surface_id and not built.get("isError") and "structuredContent" in built:
            raw_meta = built.get("_meta")
            meta_dict: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
            raw_a2ui_section = meta_dict.get(A2UI_EXTENSION)
            a2ui_section: dict[str, Any] = dict(raw_a2ui_section) if isinstance(raw_a2ui_section, Mapping) else {}
            a2ui_section.setdefault("structuredContentSurfaceId", surface_id)
            meta_dict[A2UI_EXTENSION] = a2ui_section
            built["_meta"] = meta_dict
        return built

    async def _settle_attempt(self, task_id: "str", result: "dict[str, Any]") -> "bool":
        """Settle a tool execution result onto the task store.

        Returns True if input is required, False if complete.
        """
        if self.task_store is None:
            return False
        if result.get("resultType") == "input_required":
            await self.task_store.require_input(
                task_id,
                result.get("inputRequests"),
                result.get("requestState"),
            )
            return True
        result.setdefault("resultType", "complete")
        await self.task_store.complete(task_id, result)
        return False

    async def _run_task(
        self,
        record: "TaskRecord",
        tool_name: "str",
        handler: "BaseRouteHandler",
        tool_args: "dict[str, Any]",
        context: "MCPRequestContext",
    ) -> "None":
        if self.task_store is None:
            return
        try:
            while True:
                if self.config.logging and self.registry is not None and self.registry.has_subscription_manager:
                    self.registry.subscription_manager.set_default_log_level(self.config.default_log_level)
                result = await self._execute_tool_call(tool_name, handler, tool_args, context)
                if not await self._settle_attempt(record.task_id, result):
                    return
                context.input_responses = await self.task_store.wait_for_input(record.task_id)
                context.request_state = result.get("requestState")
                context._confirmed_action = None  # noqa: SLF001
                if self.config.logging and context.session_id is not None:
                    context.log_level = await self._resolve_resumed_task_log_level(
                        context.session_id,
                        context.owner_id,
                        context.log_level,
                    )
        except JSONRPCErrorException as exc:
            await self.task_store.fail(record.task_id, exc.error)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True), contextlib.suppress(TaskLookupError):
                await self.task_store.mark_cancelled(record.task_id)
            raise
        except Exception as exc:
            _logger.exception("Background task failed: %s", record.task_id)
            with contextlib.suppress(TaskLookupError):
                await self.task_store.fail(
                    record.task_id,
                    JSONRPCError(
                        code=INTERNAL_ERROR,
                        message="Internal error",
                        data={"error": type(exc).__name__},
                    ),
                    status_message="Task execution failed.",
                )

    def _prepare_user_dependency_call(
        self,
        handler: "BaseRouteHandler",
        request: "Request[Any, Any, Any]",
        call: "ToolTaskCall",
    ) -> "tuple[str, Callable[..., Any], dict[str, Any]] | None":
        """Locate a ``current_user``/``user``/``principal`` dependency and build its invocation kwargs."""
        resolve_deps = getattr(handler, "resolve_dependencies", None)
        dependencies = resolve_deps() if callable(resolve_deps) else None
        if not isinstance(dependencies, Mapping):
            return None

        target_key = next((k for k in ("current_user", "user", "principal") if k in dependencies), None)
        provider = dependencies.get(target_key) if target_key is not None else None
        dep_fn = getattr(provider, "dependency", provider) if provider is not None else None
        if target_key is None or not callable(dep_fn):
            return None

        sig: inspect.Signature | None = None
        with contextlib.suppress(TypeError, ValueError):
            sig = inspect.signature(dep_fn)
        if sig is None:
            return None

        call_kwargs: dict[str, Any] = {}
        raw_owner = call.owner_id.removeprefix("user:") if call.owner_id is not None else None
        for param_name, param in sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if param_name in {"request", "connection"}:
                call_kwargs[param_name] = request
            elif param_name == "state":
                call_kwargs[param_name] = self.app_ref.state
            elif param_name == "scope":
                call_kwargs[param_name] = request.scope
            elif param_name in {"owner_id", "user_id", "principal_id"} and raw_owner is not None:
                call_kwargs[param_name] = raw_owner
            elif param_name not in dependencies and param.default is inspect.Parameter.empty:
                return None

        missing_required = any(
            param.default is inspect.Parameter.empty
            and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            and name not in call_kwargs
            for name, param in sig.parameters.items()
        )
        return None if missing_required else (target_key, dep_fn, call_kwargs)

    async def _rehydrate_user_from_handler_dependencies(
        self,
        handler: "BaseRouteHandler",
        request: "Request[Any, Any, Any]",
        call: "ToolTaskCall",
    ) -> "None":
        """Hydrate ``request.scope["user"]`` from a handler's ``current_user``/``user``/``principal`` dependency."""
        if call.owner_id is None and call.principal is None:
            return
        prepared = self._prepare_user_dependency_call(handler, request, call)
        if prepared is None:
            return
        target_key, dep_fn, call_kwargs = prepared

        resolved: Any = None
        with contextlib.suppress(Exception):
            resolved = dep_fn(**call_kwargs)
            if inspect.isawaitable(resolved):
                resolved = await resolved
        if resolved is None:
            return

        declared_params: Mapping[str, Any] = {}
        with contextlib.suppress(Exception):
            declared_params = handler.parsed_fn_signature.parameters

        scope = cast("dict[str, Any]", request.scope)
        if target_key in declared_params and isinstance(scope.get("user"), PrincipalProxy):
            extra = extract_principal_snapshot(resolved, owner_id=call.owner_id)
            if isinstance(extra, Mapping):
                merged = dict(scope["user"])
                merged.update({k: v for k, v in extra.items() if not k.startswith("__")})
                scope["user"] = PrincipalProxy(merged)
        else:
            scope["user"] = resolved

    async def run_task_attempt(self, call: "ToolTaskCall", user: "Any") -> "None":
        """Execute one task-augmented tool call attempt in a background worker."""
        if self.task_store is None:
            return
        scope = blank_http_scope(self.app_ref)
        if call.owner_id is not None:
            scope["litestar_mcp.owner_id"] = call.owner_id
        rehydrate_security_scope(scope, call.principal, call.owner_id)
        if user is not None:
            scope["user"] = user
        if self.config.logging and self.registry is not None and self.registry.has_subscription_manager:
            self.registry.subscription_manager.set_default_log_level(self.config.default_log_level)
        request: Request[Any, Any, Any] = Request(cast("Any", scope))
        context = MCPRequestContext(
            client_id=call.client_id,
            owner_id=call.owner_id,
            request=request,
            protocol_version=call.protocol_version,
            client_capabilities=call.client_capabilities,
            client_info=call.client_info,
            input_responses=call.input_responses,
            request_state=call.request_state,
            _confirmed_action=call.confirmed_action if self.request_state is not None and call.attempt == 1 else None,
            progress_token=call.progress_token,
            progress_reporter=(
                self._make_task_progress_reporter(call.task_id, call.session_id, owner_id=call.owner_id)
                if call.progress_token is not None
                else None
            ),
            session_id=call.session_id,
            log_level=call.log_level if self.config.logging else None,
            log_reporter=self._make_task_log_reporter(call.session_id, owner_id=call.owner_id),
            log_level_resolver=self._make_task_log_level_resolver(
                call.session_id,
                call.owner_id,
                call.log_level,
            ),
        )
        handler = self.discovered_tools.get(call.tool_name)
        if handler is None or not should_include_handler(call.tool_name, handler_tags(handler), self.config):
            await self.task_store.fail(
                call.task_id,
                JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {call.tool_name}"),
            )
            return

        if user is None:
            await self._rehydrate_user_from_handler_dependencies(handler, request, call)

        try:
            result = await self._execute_tool_call(call.tool_name, handler, call.arguments, context)
            await self._settle_attempt(call.task_id, result)
        except JSONRPCErrorException as exc:
            await self.task_store.fail(call.task_id, exc.error)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True), contextlib.suppress(TaskLookupError):
                await self.task_store.mark_cancelled(call.task_id)
            raise
        except Exception as exc:
            _logger.exception("Background task attempt failed: %s", call.task_id)
            with contextlib.suppress(TaskLookupError):
                await self.task_store.fail(
                    call.task_id,
                    JSONRPCError(
                        code=INTERNAL_ERROR,
                        message="Internal error",
                        data={"error": type(exc).__name__},
                    ),
                    status_message="Task execution failed.",
                )

    def _server_capabilities(self, *, protocol_version: "str | None" = None) -> "dict[str, Any]":
        """Build the MCP server capabilities object."""
        resources_capability: dict[str, Any] = (
            {"listChanged": True}
            if protocol_version == MCP_PROTOCOL_VERSION
            else {"subscribe": True, "listChanged": True}
        )
        capabilities: dict[str, Any] = {
            "tools": {"listChanged": True},
            "resources": resources_capability,
        }
        if self.config.logging:
            capabilities["logging"] = {}
        if self.discovered_prompts or (self.skill_catalog is not None and self.skill_catalog.expose_as_prompts):
            capabilities["prompts"] = {"listChanged": True}
        extensions: dict[str, Any] = {}
        if self.task_config is not None:
            extensions[TASKS_EXTENSION] = {}
        if self.skill_catalog is not None:
            extensions[SKILLS_EXTENSION] = {
                "directoryRead": self.skill_catalog.directory_read,
                "listChanged": self.skill_catalog.list_changed,
            }
        ui_mime_types = self._resolved_ui_mime_types()
        if ui_mime_types:
            extensions[UI_EXTENSION] = {"mimeTypes": ui_mime_types}
        a2ui_cap = self._resolved_a2ui_extension_capability()
        if a2ui_cap is not None:
            extensions[A2UI_EXTENSION] = a2ui_cap
        if extensions:
            capabilities["extensions"] = extensions
        return capabilities

    def _server_info(self) -> "dict[str, str]":
        """Return server name and version derived from MCPConfig and Litestar OpenAPI config."""
        openapi = getattr(self.app_ref, "openapi_config", None)
        return {
            "name": self.config.name or (openapi.title if openapi is not None else "Litestar MCP Server"),
            "version": openapi.version if openapi is not None else "1.0.0",
        }

    async def server_discover(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Describe the modern protocol versions, capabilities, and extensions."""
        result: dict[str, Any] = {
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "capabilities": self._server_capabilities(protocol_version=MCP_PROTOCOL_VERSION),
        }
        if self.config.instructions is not None:
            result["instructions"] = self.config.instructions
        return result

    async def initialize(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Negotiate MCP protocol version and return server capabilities and info."""
        requested = params.get("protocolVersion")
        negotiated = (
            requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS else "2025-11-25"
        )
        result: dict[str, Any] = {
            "protocolVersion": negotiated,
            "capabilities": self._server_capabilities(protocol_version=negotiated),
            "serverInfo": self._server_info(),
        }
        if self.config.instructions is not None:
            result["instructions"] = self.config.instructions
        return result

    async def ping(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Acknowledge an MCP ping health check."""
        return {}

    async def notifications_initialized(
        self, params: "dict[str, Any]", context: "MCPRequestContext"
    ) -> "dict[str, Any]":
        """Acknowledge an initialized notification."""
        return {}

    def _tool_display_name(self, handler: "BaseRouteHandler", metadata: "Mapping[str, Any]") -> "str":
        """Return a stable tool identifier for configuration error messages."""
        meta_name = metadata.get("name")
        if isinstance(meta_name, str) and meta_name:
            return meta_name
        handler_opt = getattr(handler, "opt", None) or {}
        opt_tool = handler_opt.get(self.config.opt_keys.tool)
        if isinstance(opt_tool, str) and opt_tool:
            return opt_tool
        handler_name = getattr(handler, "name", None)
        if isinstance(handler_name, str) and handler_name:
            return handler_name
        fn = get_handler_function(handler) if hasattr(handler, "fn") else None
        fn_name = getattr(fn, "__name__", None)
        return fn_name if isinstance(fn_name, str) and fn_name else "tool"

    def _resolve_tool_output_schema(
        self,
        handler: "BaseRouteHandler",
        metadata: "Mapping[str, Any]",
    ) -> "dict[str, Any] | None":
        """Resolve effective MCP `outputSchema` across `handler.opt`, decorator metadata, and `MCPConfig`."""
        try:
            return resolve_tool_output_schema(handler, metadata, self.config, require_object_root=True)
        except ValueError as exc:
            label = self._tool_display_name(handler, metadata)
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INTERNAL_ERROR,
                    message=f"Tool '{label}' output_schema must resolve to root type 'object'",
                )
            ) from exc
        except TypeError as exc:
            label = self._tool_display_name(handler, metadata)
            detail = str(exc)
            normalized_detail = f"{detail[:1].lower()}{detail[1:]}" if detail else detail
            raise JSONRPCErrorException(
                JSONRPCError(code=INTERNAL_ERROR, message=f"Tool '{label}' has {normalized_detail}")
            ) from exc

    def _reserved_a2ui_handlers(self) -> "dict[str, A2UIReservedToolHandler]":
        """Return active `A2UIConfig` callbacks keyed by reserved `a2ui_*` tool name."""
        a2ui_cfg = self.config.a2ui_config
        if a2ui_cfg is None or a2ui_cfg.enabled is False:
            return {}
        candidates = (
            ("a2ui_action", a2ui_cfg.action_handler),
            ("a2ui_error", a2ui_cfg.error_handler),
            ("a2ui_call_function", a2ui_cfg.call_function_handler),
            ("a2ui_function_response", a2ui_cfg.function_response_handler),
        )
        return {name: handler for name, handler in candidates if handler is not None}

    def _require_a2ui_tool_capability(self, tool_name: "str", context: "MCPRequestContext") -> "None":
        """Reject reserved `a2ui_*` calls lacking UI capabilities with `-32021` (2026-07-28) or `-32602` (2025-*)."""
        if context.a2ui_capabilities is not None or context.ui_capabilities is not None:
            return
        code = (
            MISSING_REQUIRED_CLIENT_CAPABILITY if context.protocol_version == MCP_PROTOCOL_VERSION else INVALID_PARAMS
        )
        raise JSONRPCErrorException(
            JSONRPCError(
                code=code,
                message=f"Tool '{tool_name}' requires A2UI or MCP Apps client UI capabilities",
                data={"requiredCapabilities": {"extensions": {A2UI_EXTENSION: {}}}},
            )
        )

    async def _call_reserved_a2ui_handler(
        self,
        tool_name: "str",
        handler: "A2UIReservedToolHandler",
        tool_args: "dict[str, Any]",
        context: "MCPRequestContext",
    ) -> "dict[str, Any]":
        """Invoke a configured `A2UIConfig` reserved tool callback and normalize its MCP tool result."""
        try:
            token = _request_context.set(context)
            try:
                raw_result = handler(tool_args, context)
                result = await raw_result if inspect.isawaitable(raw_result) else raw_result
            finally:
                _request_context.reset(token)
        except MCPToolErrorResult as err:
            return _build_tool_result(
                err.content,
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
            )
        except JSONRPCErrorException:
            raise
        except Exception as exc:  # noqa: BLE001
            return _build_tool_result(
                {"error": str(exc)},
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
            )
        return _build_tool_result(
            result,
            is_error=False,
            max_blob_bytes=self.config.max_blob_bytes,
        )

    def build_tool_entries(self, *, include_app_only: "bool" = True) -> "list[dict[str, Any]]":
        """Build the unpaginated list of advertised MCP tool specifications."""
        tools: list[dict[str, Any]] = []
        for name, handler in sorted(self.discovered_tools.items()):
            if not should_include_handler(name, handler_tags(handler), self.config):
                continue

            fn = get_handler_function(handler)
            metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
            title, icons, meta = resolve_descriptor_fields(handler, kind="tool", opt_keys=self.config.opt_keys)
            if name in A2UI_RESERVED_TOOLS:
                merged = copy.deepcopy(dict(meta)) if isinstance(meta, Mapping) else {}
                raw_a2ui_ns = merged.get(A2UI_EXTENSION)
                a2ui_ns = dict(raw_a2ui_ns) if isinstance(raw_a2ui_ns, Mapping) else {}
                a2ui_ns["visibility"] = ["app"]
                merged[A2UI_EXTENSION] = a2ui_ns
                raw_ui_ns = merged.get("ui")
                ui_ns = dict(raw_ui_ns) if isinstance(raw_ui_ns, Mapping) else {}
                ui_ns["visibility"] = ["app"]
                merged["ui"] = ui_ns
                meta = merged
            if not is_model_visible_tool_meta(meta, include_app_only=include_app_only):
                continue
            tool_entry: dict[str, Any] = {
                "name": name,
                "description": render_description(
                    handler, fn, kind="tool", fallback_name=name, opt_keys=self.config.opt_keys
                ),
                "inputSchema": copy.deepcopy(metadata["input_schema"])
                if "input_schema" in metadata
                else cached_schema_for_handler(handler),
            }
            output_schema = self._resolve_tool_output_schema(handler, metadata)
            if output_schema is not None:
                tool_entry["outputSchema"] = output_schema
            annotations = resolve_tool_annotations(handler, metadata, self.config)
            if annotations:
                tool_entry["annotations"] = annotations
            _apply_descriptor_fields(tool_entry, title=title, icons=icons, meta=meta)
            tools.append(tool_entry)

        reserved_handlers = self._reserved_a2ui_handlers()
        if reserved_handlers:
            reserved_schemas = a2ui_reserved_tool_schemas()
            for name, reserved_handler in sorted(reserved_handlers.items()):
                if name in self.discovered_tools or not should_include_handler(name, set(), self.config):
                    continue
                meta = a2ui_reserved_tool_meta()
                if not is_model_visible_tool_meta(meta, include_app_only=include_app_only):
                    continue
                reserved_entry: dict[str, Any] = {
                    "name": name,
                    "description": inspect.getdoc(reserved_handler)
                    or _RESERVED_A2UI_TOOL_DESCRIPTIONS.get(name, f"Reserved A2UI tool: {name}"),
                    "inputSchema": reserved_schemas[name],
                }
                _apply_descriptor_fields(reserved_entry, title=None, icons=None, meta=meta)
                tools.append(reserved_entry)
            tools.sort(key=lambda entry: entry["name"])
        return tools

    async def tools_list(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Return a paginated list of registered MCP tools matching active filters."""
        include_app_only = not (
            self.config.filter_app_only_tools
            and context.client_capabilities is not None
            and context.ui_capabilities is None
            and context.a2ui_capabilities is None
        )
        tools = self.build_tool_entries(include_app_only=include_app_only)
        page, next_cursor = _paginate_list(tools, params, self.config.list_page_size)
        result: dict[str, Any] = {"tools": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        if self.config.filter_app_only_tools:
            result["cacheScope"] = "private"
        return result

    def _resolve_tool_task_support(
        self,
        handler: "BaseRouteHandler",
        metadata: "Mapping[str, Any]",
    ) -> "str | None":
        """Resolve effective MCP task support mode across decorator metadata and route/controller/router opt."""
        raw_meta = metadata.get("task_support") if metadata.get("task_support") is not None else metadata.get("task")
        if raw_meta is not None:
            return normalize_task_support(raw_meta)
        handler_opt = getattr(handler, "opt", None) or {}
        opt_keys = self.config.opt_keys
        raw_opt = (
            handler_opt.get(opt_keys.task) if opt_keys.task in handler_opt else handler_opt.get(opt_keys.task_support)
        )
        return normalize_task_support(raw_opt)

    def _resolve_tool_queue(
        self,
        handler: "BaseRouteHandler",
        metadata: "Mapping[str, Any]",
    ) -> "str | bool | None":
        """Resolve effective queue override across decorator metadata and route/controller/router opt."""
        if "queue" in metadata and metadata["queue"] is not None:
            return cast("str | bool | None", metadata["queue"])
        handler_opt = getattr(handler, "opt", None) or {}
        return cast("str | bool | None", handler_opt.get(self.config.opt_keys.queue))

    async def tools_call(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Invoke a registered MCP tool synchronously or promote it to a background task."""
        state_manager = self.request_state
        protected_retry = state_manager is not None and ("requestState" in params or "inputResponses" in params)
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            if protected_retry:
                raise _invalid_continuation()
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'name'"))

        handler = self.discovered_tools.get(tool_name)
        reserved_handler: A2UIReservedToolHandler | None = None
        if handler is None:
            candidate = self._reserved_a2ui_handlers().get(tool_name)
            if candidate is None or not should_include_handler(tool_name, set(), self.config):
                if protected_retry:
                    raise _invalid_continuation()
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {tool_name}"))
            reserved_handler = candidate
        elif not should_include_handler(tool_name, handler_tags(handler), self.config):
            if protected_retry:
                raise _invalid_continuation()
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {tool_name}"))

        if tool_name in A2UI_RESERVED_TOOLS:
            self._require_a2ui_tool_capability(tool_name, context)

        metadata: dict[str, Any] = {}
        handler_opt: dict[str, Any] = {}
        if handler is not None:
            fn = get_handler_function(handler)
            metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
            handler_opt = getattr(handler, "opt", None) or {}
            required_capabilities = metadata.get("required_client_capabilities") or handler_opt.get(
                self.config.opt_keys.required_client_capabilities
            )
            if required_capabilities is not None:
                if not isinstance(required_capabilities, dict):
                    raise JSONRPCErrorException(
                        JSONRPCError(
                            code=INTERNAL_ERROR,
                            message=f"Tool '{tool_name}' has invalid required client capability metadata",
                        )
                    )
                client_capabilities = context.client_capabilities or {}
                missing_capabilities = {
                    name: declaration
                    for name, declaration in required_capabilities.items()
                    if name not in client_capabilities
                }
                if missing_capabilities:
                    raise JSONRPCErrorException(
                        JSONRPCError(
                            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                            message=f"Tool '{tool_name}' requires additional client capabilities",
                            data={"requiredCapabilities": missing_capabilities},
                        )
                    )

        tool_args = params.get("arguments", {})
        if not isinstance(tool_args, dict):
            if protected_retry:
                raise _invalid_continuation()
            return _build_tool_result(
                {"error": "Tool arguments must be an object"},
                is_error=True,
                max_blob_bytes=self.config.max_blob_bytes,
            )

        if handler is None:
            return await self._call_reserved_a2ui_handler(
                tool_name,
                cast("A2UIReservedToolHandler", reserved_handler),
                tool_args,
                context,
            )

        task_support = self._resolve_tool_task_support(handler, metadata)
        extensions = (context.client_capabilities or {}).get("extensions", {})
        task_capable = isinstance(extensions, dict) and TASKS_EXTENSION in extensions
        task_store = self.task_store
        tasks_ready = self.task_config is not None and task_store is not None and task_capable
        if task_support == "required" and not tasks_ready:
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                    message=f"Tool '{tool_name}' requires the {TASKS_EXTENSION} client capability",
                    data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
                )
            )
        is_continuation = context.input_responses is not None
        if state_manager is not None:
            is_continuation = protected_retry
            if is_continuation:
                responses = params.get("inputResponses")
                if "inputResponses" in params and not isinstance(responses, dict):
                    raise _invalid_continuation()
                binding = state_manager.bind(context, tool_name, tool_args)
                redeemed = await state_manager.redeem(params.get("requestState"), binding, responses)
                if redeemed.requests:
                    return await state_manager.issue(redeemed, binding)
                context = replace(
                    context,
                    request_state=redeemed.state,
                    input_responses=redeemed.responses or None,
                    _confirmed_action=redeemed.confirmation_id,
                )
        task_input_before_start = metadata.get("task_input_before_start") or handler_opt.get(
            self.config.opt_keys.task_input_before_start
        )
        if (
            task_support not in {"optional", "required"}
            or task_store is None
            or self.task_config is None
            or not task_capable
            or (task_input_before_start and not is_continuation)
        ):
            return await self._execute_tool_call(tool_name, handler, tool_args, context, seal_state=True)

        route_queue = self._resolve_tool_queue(handler, metadata)
        force_in_process = route_queue in (False, "in_process")
        raw_executor = None if force_in_process or self.task_config is None else self.task_config.executor
        executor = None if isinstance(raw_executor, (bool, str)) else raw_executor

        if executor is not None:
            req_scope = cast("dict[str, Any]", context.request.scope) if context.request is not None else {}
            principal_snapshot = extract_principal_snapshot(
                req_scope.get("user"),
                req_scope.get("auth"),
                req_scope.get("litestar_security"),
                context.owner_id,
            )
            target_queue = route_queue if isinstance(route_queue, str) and route_queue else None
            call = ToolTaskCall(
                task_id="",
                tool_name=tool_name,
                arguments=tool_args,
                owner_id=context.owner_id,
                principal=principal_snapshot,
                queue=target_queue,
                client_id=context.client_id,
                protocol_version=context.protocol_version,
                client_capabilities=context.client_capabilities,
                client_info=context.client_info,
                input_responses=context.input_responses,
                request_state=context.request_state,
                confirmed_action=context._confirmed_action,  # noqa: SLF001
                progress_token=context.progress_token,
                session_id=context.session_id,
                log_level=context.log_level,
            )
            record = await task_store.create(context.owner_id, local=False)
            call = msgspec.structs.replace(call, task_id=record.task_id)
            await task_store.set_dispatch(record.task_id, call)
            try:
                await executor.submit(record, call)
            except Exception as exc:
                _logger.exception("Task executor submission failed: %s", record.task_id)
                submit_error = JSONRPCError(
                    code=INTERNAL_ERROR,
                    message="Task submission failed",
                    data={"error": type(exc).__name__},
                )
                with contextlib.suppress(TaskLookupError):
                    await task_store.fail(record.task_id, submit_error)
                raise JSONRPCErrorException(submit_error) from exc
            return {"resultType": "task", **record.to_dict()}

        record = await task_store.create(context.owner_id)
        bg_request = context.request
        if bg_request is not None:
            bg_scope = dict(cast("dict[str, Any]", bg_request.scope))
            bg_state = dict(cast("dict[str, Any]", bg_scope.get("state") or {}))
            bg_state.pop("dishka_container", None)
            bg_scope["state"] = bg_state
            bg_request = Request(cast("Any", bg_scope))
        bg_context = replace(
            context,
            request=bg_request,
            progress_reporter=(
                self._make_task_progress_reporter(record.task_id, context.session_id, owner_id=context.owner_id)
                if context.progress_token is not None
                else None
            ),
            log_reporter=self._make_task_log_reporter(context.session_id, owner_id=context.owner_id),
            log_level_resolver=self._make_task_log_level_resolver(
                context.session_id,
                context.owner_id,
                context.log_level,
            ),
        )
        background_task = asyncio.create_task(self._run_task(record, tool_name, handler, tool_args, bg_context))
        await task_store.attach_runner(record.task_id, background_task)
        return {"resultType": "task", **record.to_dict()}

    def _openapi_resource_enabled(self) -> "bool":
        return (
            self.app_ref is not None
            and getattr(self.app_ref, "openapi_config", None) is not None
            and not (self.config.exclude_operations and "openapi" in self.config.exclude_operations)
        )

    async def resources_list(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Return a paginated list of concrete MCP resources and visible skill files."""
        resources: list[dict[str, Any]] = []
        if self._openapi_resource_enabled():
            resources.append(
                {
                    "uri": "litestar://openapi",
                    "name": "openapi",
                    "description": "OpenAPI schema for this Litestar application",
                    "mimeType": "application/json",
                }
            )
        for name, handler in self.discovered_resources.items():
            if not should_include_handler(name, handler_tags(handler), self.config):
                continue

            fn = get_handler_function(handler)
            uri = _resource_uri(name, handler, self.config)
            entry: dict[str, Any] = {
                "uri": uri,
                "name": name,
                "description": render_description(
                    handler,
                    fn,
                    kind="resource",
                    fallback_name=name,
                    opt_keys=self.config.opt_keys,
                ),
                "mimeType": _resource_mime_type(handler, self.config, uri=uri),
            }
            title, icons, meta = resolve_descriptor_fields(handler, kind="resource", opt_keys=self.config.opt_keys)
            _apply_descriptor_fields(entry, title=title, icons=icons, meta=meta)
            resources.append(entry)
        if self.skill_catalog is not None:
            token = _request_context.set(context)
            try:
                for skill in await self.skill_catalog.list_skills(context.request):
                    if self._should_include_skill(skill):
                        resources.extend(skill.to_resources())
            finally:
                _request_context.reset(token)
        page, next_cursor = _paginate_list(resources, params, self.config.list_page_size)
        result: dict[str, Any] = {"resources": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    async def resources_templates_list(
        self, params: "dict[str, Any]", context: "MCPRequestContext"
    ) -> "dict[str, Any]":
        """Return a paginated list of registered RFC 6570 resource URI templates."""
        if self.registry is None:
            return {"resourceTemplates": []}
        templates = []
        for entry in self.registry.templates.values():
            if not should_include_handler(entry.name, handler_tags(entry.handler), self.config):
                continue
            fn = get_handler_function(entry.handler)
            template_entry: dict[str, Any] = {
                "uriTemplate": entry.template,
                "name": entry.name,
                "description": render_description(
                    entry.handler,
                    fn,
                    kind="resource",
                    fallback_name=entry.name,
                    opt_keys=self.config.opt_keys,
                ),
                "mimeType": _resource_mime_type(entry.handler, self.config, uri=entry.template),
            }
            title, icons, meta = resolve_descriptor_fields(
                entry.handler,
                kind="resource",
                opt_keys=self.config.opt_keys,
                override_source=entry,
            )
            _apply_descriptor_fields(template_entry, title=title, icons=icons, meta=meta)
            templates.append(template_entry)
        page, next_cursor = _paginate_list(templates, params, self.config.list_page_size)
        result: dict[str, Any] = {"resourceTemplates": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    async def resources_read(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Read the contents of a concrete resource, skill file, or URI-template resource."""
        uri = params.get("uri", "")
        if not isinstance(uri, str) or not uri:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Invalid resource URI: {uri}"))

        if uri == "litestar://openapi" and self._openapi_resource_enabled():
            return {
                "contents": [
                    {
                        "uri": "litestar://openapi",
                        "mimeType": "application/json",
                        "text": encode_json(_without_undefined_values(self.app_ref.openapi_schema.to_schema())).decode(
                            "utf-8"
                        ),
                    }
                ]
            }

        if self.skill_catalog is not None and uri.startswith(SKILL_URI_PREFIX):
            token = _request_context.set(context)
            try:
                match = await self.skill_catalog.get_file(context.request, uri)
                if match is None or not self._should_include_skill(match.skill):
                    raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))
                skill_file = match.file
                if not _is_text_media_type(skill_file.mime_type):
                    try:
                        enforce_blob_size(skill_file.size, max_blob_bytes=self.config.max_blob_bytes)
                    except ValueError as exc:
                        raise JSONRPCErrorException(mcp_error_for_resource_read(exc, detail=str(exc))) from exc
                try:
                    body = await self.skill_catalog.read_file(context.request, match)
                except SkillIntegrityError as exc:
                    _logger.exception("Skill file integrity check failed: %s", uri)
                    raise JSONRPCErrorException(mcp_error_for_resource_read(exc)) from exc
                except LookupError as exc:
                    raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri)) from exc
                except OSError as exc:
                    _logger.exception("Skill file read failed: %s", uri)
                    raise JSONRPCErrorException(mcp_error_for_skill_file_unreadable(uri)) from exc
            finally:
                _request_context.reset(token)
            try:
                content = _resource_content_from_bytes(
                    uri, body, mime_type=skill_file.mime_type, max_blob_bytes=self.config.max_blob_bytes
                )
            except ValueError as exc:
                raise JSONRPCErrorException(mcp_error_for_resource_read(exc, detail=str(exc))) from exc
            meta = (
                skill_file.meta
                if skill_file.meta is not None
                else (match.skill.meta if skill_file.relative_path == "SKILL.md" else None)
            )
            if meta:
                content["_meta"] = copy.deepcopy(dict(meta))
            return {"contents": [content]}

        resource_match = next(
            (
                (name, handler)
                for name, handler in self.discovered_resources.items()
                if _resource_uri(name, handler, self.config) == uri
            ),
            None,
        )
        if resource_match is not None:
            resource_name, handler = resource_match
            if not should_include_handler(resource_name, handler_tags(handler), self.config):
                raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))
            return await self._read_matched_resource(handler, {}, uri, context)

        template_entries = self.registry.templates.values() if self.registry is not None else ()
        for entry in template_entries:
            extracted = match_uri(entry.template, uri)
            if extracted is None:
                continue
            if not should_include_handler(entry.name, handler_tags(entry.handler), self.config):
                continue
            return await self._read_matched_resource(
                entry.handler,
                dict(extracted),
                uri,
                context,
                template_entry=entry,
            )

        raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))

    async def _read_matched_resource(
        self,
        handler: "BaseRouteHandler",
        path_params: "dict[str, Any]",
        uri: "str",
        context: "MCPRequestContext",
        *,
        template_entry: "ResourceTemplate | None" = None,
    ) -> "dict[str, Any]":
        """Execute one matched resource handler and normalize its MCP resource response."""
        try:
            token = _request_context.set(context)
            try:
                response = await execute_handler_response(
                    handler,
                    self.app_ref,
                    path_params,
                    request=context.request,
                )
            finally:
                _request_context.reset(token)
        except MCPToolErrorResult as err:
            raise JSONRPCErrorException(mcp_error_for_resource_read(err)) from err
        except Exception as exc:
            _logger.exception("Resource handler execution failed: %s", uri)
            raise JSONRPCErrorException(mcp_error_for_resource_read(exc)) from exc

        if isinstance(response.content, MCPInputRequiredResult):
            return response.content.to_result()
        explicit_mime = _explicit_resource_mime_type(handler, self.config)
        effective_explicit_mime = explicit_mime or (A2UI_MIME_TYPE if uri.lower().startswith(A2UI_URI_SCHEME) else None)
        try:
            content = _resource_content_from_response(
                uri,
                response,
                fallback_mime_type=_resource_mime_type(handler, self.config, uri=uri),
                explicit_mime_type=effective_explicit_mime,
                handler_media_type=_handler_media_type(handler),
                max_blob_bytes=self.config.max_blob_bytes,
            )
        except ValueError as exc:
            raise JSONRPCErrorException(mcp_error_for_resource_read(exc, detail=str(exc))) from exc

        _, _, meta = resolve_descriptor_fields(
            handler,
            kind="resource",
            opt_keys=self.config.opt_keys,
            override_source=template_entry,
        )
        if meta is not None:
            content["_meta"] = meta
        return {"contents": [content]}

    async def resources_subscribe(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Subscribe the active `2025-*` MCP session to change notifications for `uri`."""
        uri = _validate_subscription_uri(params.get("uri"))
        if context.session_id is None:
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INVALID_PARAMS,
                    message="resources/subscribe requires an active Mcp-Session-Id session",
                )
            )
        if self.config.subscription_authorizer is not None:
            if context.request is None:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message="Subscription authorization requires an HTTP request context",
                    )
                )
            allowed = await evaluate_subscription_authorizer(self.config.subscription_authorizer, context.request, uri)
            if not allowed:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Not authorized to subscribe to resource: {uri}",
                    )
                )
        try:
            session = await get_session_store(self.app_ref, self.config).add_subscription(
                context.session_id,
                context.owner_id,
                uri,
            )
        except ValueError as exc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
        if session is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Session not found or expired"))
        if self.registry is not None and self.registry.has_subscription_manager:
            await self.registry.subscription_manager.add_resource_subscription(context.session_id, uri)
        return {}

    async def resources_unsubscribe(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Unsubscribe the active `2025-*` MCP session from change notifications for `uri`."""
        uri = _validate_subscription_uri(params.get("uri"))
        if context.session_id is None:
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INVALID_PARAMS,
                    message="resources/unsubscribe requires an active Mcp-Session-Id session",
                )
            )
        session = await get_session_store(self.app_ref, self.config).remove_subscription(
            context.session_id,
            context.owner_id,
            uri,
        )
        if session is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Session not found or expired"))
        if self.registry is not None and self.registry.has_subscription_manager:
            await self.registry.subscription_manager.remove_resource_subscription(context.session_id, uri)
        return {}

    async def logging_set_level(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Set the active minimum RFC 5424 log severity for the current MCP session."""
        if not self.config.logging:
            raise JSONRPCErrorException(
                JSONRPCError(code=METHOD_NOT_FOUND, message="Method not found: logging/setLevel")
            )
        level = params.get("level")
        if not isinstance(level, str) or level not in LOG_LEVEL_SEVERITY:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Invalid logging level: {level!r}"))
        if context.session_id is None:
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INVALID_PARAMS,
                    message="logging/setLevel requires an active Mcp-Session-Id session",
                )
            )
        session = await get_session_store(self.app_ref, self.config).set_log_level(
            context.session_id,
            context.owner_id,
            level,
        )
        if session is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Session not found or expired"))
        if self.registry is not None and self.registry.has_subscription_manager:
            self.registry.subscription_manager.set_session_log_level(context.session_id, level)
        return {}

    async def skills_list(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """List every skill in the catalog matching active filters, one atomic entry per skill."""
        if self.skill_catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Skills are not configured"))
        raw_tags = params.get("tags")
        if raw_tags is not None and (
            not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags)
        ):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="Param 'tags' must be a list of strings")
            )
        raw_query = params.get("query")
        if raw_query is not None and not isinstance(raw_query, str):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Param 'query' must be a string"))
        token = _request_context.set(context)
        try:
            skills = await self.skill_catalog.list_skills(context.request)
        finally:
            _request_context.reset(token)
        visible_skills = [skill for skill in skills if self._should_include_skill(skill)]
        filtered_skills = filter_skills(visible_skills, tags=raw_tags, query=raw_query)
        entries = [skill.to_entry() for skill in filtered_skills]
        page, next_cursor = _paginate_list(entries, params, self.config.list_page_size)
        result: dict[str, Any] = {"skills": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    async def skills_get(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Return one skill's manifest by its ``skill://`` URI."""
        if self.skill_catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Skills are not configured"))
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'uri'"))
        token = _request_context.set(context)
        try:
            skill = await self.skill_catalog.get(context.request, uri)
        finally:
            _request_context.reset(token)
        if skill is None or not self._should_include_skill(skill):
            raise JSONRPCErrorException(mcp_error_for_skill_not_found(uri))
        return {"skill": skill.to_entry()}

    async def resources_directory_read(
        self, params: "dict[str, Any]", context: "MCPRequestContext"
    ) -> "dict[str, Any]":
        """List the files and subdirectories directly under a ``skill://`` directory URI."""
        if self.skill_catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Skills are not configured"))
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'uri'"))
        parsed = parse_skill_uri(uri)
        if parsed is None:
            raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))
        skill_name, relative_path = parsed
        token = _request_context.set(context)
        try:
            skill = await self.skill_catalog.get_skill(context.request, skill_name)
            if skill is None or not self._should_include_skill(skill):
                raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))
            children = skill.list_directory(relative_path)
        finally:
            _request_context.reset(token)
        if children is None:
            raise JSONRPCErrorException(mcp_error_for_resource_not_found(uri))
        page, next_cursor = _paginate_list(children, params, self.config.list_page_size)
        result: dict[str, Any] = {"resources": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    async def completion_complete(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Return argument auto-completion suggestions for prompts or resource templates."""
        return {"completion": {"values": [], "total": 0, "hasMore": False}}

    async def prompts_list(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Return a paginated list of registered and projected MCP prompts matching active filters."""
        prompts = [
            render_prompt_entry(registration, self.config)
            for registration in self.discovered_prompts.values()
            if should_include_prompt(registration, self.config)
        ]
        if self.skill_catalog is not None and self.skill_catalog.expose_as_prompts:
            token = _request_context.set(context)
            try:
                skills = await self.skill_catalog.list_skills(context.request)
            finally:
                _request_context.reset(token)
            for skill in skills:
                if skill.name in self.discovered_prompts:
                    continue
                if not self._should_include_skill(skill):
                    continue
                skill_prompt: dict[str, Any] = {
                    "name": skill.name,
                    "description": skill.description,
                }
                if skill.title is not None:
                    skill_prompt["title"] = skill.title
                if skill.icons:
                    skill_prompt["icons"] = [copy.deepcopy(dict(icon)) for icon in skill.icons]
                if skill.meta:
                    skill_prompt["_meta"] = copy.deepcopy(dict(skill.meta))
                prompts.append(skill_prompt)
        page, next_cursor = _paginate_list(prompts, params, self.config.list_page_size)
        result: dict[str, Any] = {"prompts": page}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        return result

    async def prompts_get(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Render a registered or skill-projected MCP prompt with caller-supplied string arguments."""
        prompt_name = params.get("name")
        if not isinstance(prompt_name, str) or not prompt_name:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'name'"))

        registration = self.discovered_prompts.get(prompt_name)
        if registration is None:
            if self.skill_catalog is not None and self.skill_catalog.expose_as_prompts:
                return await self._get_skill_prompt(prompt_name, params, context, self.skill_catalog)
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {prompt_name}"))
        if not should_include_prompt(registration, self.config):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {prompt_name}"))

        prompt_args = params.get("arguments", {})
        if not isinstance(prompt_args, dict):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Prompt arguments must be an object"))

        for arg_key, arg_val in prompt_args.items():
            if not isinstance(arg_val, str):
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Argument '{arg_key}' must be a string, got {type(arg_val).__name__}",
                    )
                )

        resolved_description = resolve_prompt_description(registration, self.config)

        if registration.handler is not None:
            declared_args = registration.get_arguments()
            declared_names = {arg["name"] for arg in declared_args}
            missing = [arg["name"] for arg in declared_args if arg.get("required") and arg["name"] not in prompt_args]
            if missing:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Missing required prompt argument(s): {', '.join(sorted(missing))}",
                    )
                )
            unknown = [name for name in prompt_args if name not in declared_names]
            if unknown:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=(
                            f"Unknown prompt argument(s): {', '.join(sorted(unknown))}. "
                            "Prompt handlers should declare scalar arguments only; "
                            "any 'data' body parameter on the handler is ignored by prompts/get."
                        ),
                    )
                )

            try:
                token = _request_context.set(context)
                try:
                    result = await execute_handler(
                        registration.handler,
                        self.app_ref,
                        prompt_args,
                        request=context.request,
                    )
                finally:
                    _request_context.reset(token)
            except MCPToolErrorResult as err:
                _logger.warning(
                    "Prompt handler returned error result: %s (status=%d)",
                    prompt_name,
                    err.status_code,
                )
                raise JSONRPCErrorException(mcp_error_for_prompt_execution(err)) from err
            except JSONRPCErrorException:
                raise
            except Exception as exc:
                _logger.exception("Prompt handler execution failed: %s", prompt_name)
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INTERNAL_ERROR,
                        message="Prompt execution failed",
                        data={"error": type(exc).__name__},
                    )
                ) from exc
            if isinstance(result, MCPInputRequiredResult):
                return result.to_result()
            handler_result: dict[str, Any]
            if isinstance(result, dict) and "messages" in result:
                handler_result = result
            else:
                handler_result = {"messages": _normalize_prompt_result(result)}
            handler_result["messages"] = apply_prompt_instructions(
                handler_result["messages"],
                registration.instructions,
            )
            if resolved_description is not None and "description" not in handler_result:
                handler_result["description"] = resolved_description
            return handler_result

        if registration.fn is not None:
            try:
                inspect.signature(registration.fn).bind(**prompt_args)
            except TypeError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Invalid prompt arguments: {exc!s}")
                ) from exc

            try:
                token = _request_context.set(context)
                try:
                    result = registration.fn(**prompt_args)
                    if inspect.isawaitable(result):
                        result = await result
                finally:
                    _request_context.reset(token)
            except Exception as exc:
                _logger.exception("Prompt function execution failed: %s", prompt_name)
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INTERNAL_ERROR,
                        message="Prompt execution failed",
                        data={"error": type(exc).__name__},
                    )
                ) from exc
            if isinstance(result, MCPInputRequiredResult):
                return result.to_result()
            messages = _normalize_prompt_result(result)
            messages = apply_prompt_instructions(messages, registration.instructions)
            get_result: dict[str, Any] = {"messages": messages}
            if resolved_description is not None and "description" not in get_result:
                get_result["description"] = resolved_description
            return get_result

        raise JSONRPCErrorException(JSONRPCError(code=INTERNAL_ERROR, message=f"Prompt has no callable: {prompt_name}"))

    async def tasks_get(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Retrieve the current status and result of a background MCP task."""
        _require_tasks_capability(context)
        if self.task_store is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Task store not configured"))
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'taskId'"))
        try:
            record = await self.task_store.get(task_id, context.owner_id)
        except TaskLookupError as exc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
        return record.to_dict()

    async def tasks_update(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Supply interactive input responses to a task awaiting client input and resume execution."""
        _require_tasks_capability(context)
        if self.task_store is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Task store not configured"))
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'taskId'"))
        input_responses = params.get("inputResponses")
        if not isinstance(input_responses, dict):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="The 'inputResponses' parameter must be an object")
            )
        try:
            responses = await self.task_store.update(task_id, context.owner_id, input_responses)
            raw_executor = self.task_config.executor if self.task_config is not None else None
            executor = None if isinstance(raw_executor, (bool, str)) else raw_executor
            if responses is not None and executor is not None and not self.task_store.has_local_runner(task_id):
                record = await self.task_store.get(task_id, context.owner_id)
                dispatch = await self.task_store.get_dispatch(task_id)
                if dispatch is None:
                    await self.task_store.fail(
                        task_id, JSONRPCError(code=INTERNAL_ERROR, message="Task dispatch is missing")
                    )
                else:
                    merged_responses = dict(dispatch.input_responses or {})
                    merged_responses.update(responses)
                    refreshed_log_level = (
                        await self._resolve_resumed_task_log_level(
                            dispatch.session_id,
                            dispatch.owner_id,
                            dispatch.log_level,
                        )
                        if self.config.logging and dispatch.session_id is not None
                        else dispatch.log_level
                    )
                    call = msgspec.structs.replace(
                        dispatch,
                        input_responses=merged_responses,
                        request_state=record.request_state,
                        confirmed_action=None,
                        attempt=dispatch.attempt + 1,
                        log_level=refreshed_log_level,
                    )
                    await self.task_store.set_dispatch(task_id, call)
                    await self.task_store.delete_job_id(task_id)
                    try:
                        await executor.resume(call)
                    except Exception as exc:
                        _logger.exception("Task executor resume failed: %s", task_id)
                        resume_error = JSONRPCError(
                            code=INTERNAL_ERROR,
                            message="Task resume failed",
                            data={"error": type(exc).__name__},
                        )
                        with contextlib.suppress(TaskLookupError):
                            await self.task_store.fail(task_id, resume_error)
                        raise JSONRPCErrorException(resume_error) from exc
        except TaskLookupError as exc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
        return {}

    async def tasks_cancel(self, params: "dict[str, Any]", context: "MCPRequestContext") -> "dict[str, Any]":
        """Request cancellation of an in-flight MCP background task."""
        _require_tasks_capability(context)
        if self.task_store is None:
            raise JSONRPCErrorException(JSONRPCError(code=METHOD_NOT_FOUND, message="Task store not configured"))
        task_id = params.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'taskId'"))
        try:
            raw_executor = self.task_config.executor if self.task_config is not None else None
            executor = None if isinstance(raw_executor, (bool, str)) else raw_executor
            if executor is not None and not self.task_store.has_local_runner(task_id):
                record = await self.task_store.get(task_id, context.owner_id)
                await executor.cancel(record)
            else:
                await self.task_store.cancel(task_id, context.owner_id)
        except TaskLookupError as exc:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=str(exc))) from exc
        return {}

    def _make_task_progress_reporter(
        self,
        task_id: "str",
        session_id: "str | None",
        owner_id: "str | None" = None,
    ) -> "Callable[[dict[str, Any]], Awaitable[None]]":
        """Build a background progress reporter updating task `status_message` and session SSE streams."""

        async def _report(params: "dict[str, Any]") -> "None":
            message = params.get("message")
            if self.task_store is not None and isinstance(message, str):
                await self.task_store.update_status_message(task_id, message)
            if session_id is not None and self.registry is not None and self.registry.has_subscription_manager:
                await self.registry.subscription_manager.publish(
                    "notifications/progress",
                    params,
                    owner_id=owner_id,
                    session_id=session_id,
                    strict_owner=True,
                    strict_session=True,
                )

        return _report

    def _make_task_log_reporter(
        self,
        session_id: "str | None",
        owner_id: "str | None" = None,
    ) -> "Callable[[str, Any, str | None], Awaitable[None]] | None":
        """Build a background log reporter publishing `notifications/message` entries when logging is enabled."""
        if not self.config.logging:
            return None

        async def _report_log(level: "str", data: "Any", logger_name: "str | None") -> "None":
            if self.registry is None or not self.registry.has_subscription_manager:
                return
            payload: dict[str, Any] = {"level": level, "data": data}
            if logger_name is not None:
                payload["logger"] = logger_name
            await self.registry.subscription_manager.publish(
                "notifications/message",
                payload,
                owner_id=owner_id,
                session_id=session_id,
                strict_owner=True,
                strict_session=True,
            )

        return _report_log

    async def _resolve_resumed_task_log_level(
        self,
        session_id: "str",
        owner_id: "str | None",
        current_log_level: "str | None",
    ) -> "str | None":
        """Resolve the latest session log severity threshold from `MCPSessionStore` or `SubscriptionManager`."""
        session = await get_session_store(self.app_ref, self.config).get(session_id, owner_id)
        if session is not None and session.log_level is not None and session.log_level in LOG_LEVEL_SEVERITY:
            if self.registry is not None and self.registry.has_subscription_manager:
                self.registry.subscription_manager.set_session_log_level(session_id, session.log_level)
            return session.log_level
        if self.registry is not None and self.registry.has_subscription_manager:
            fallback = (
                current_log_level
                if current_log_level is not None and current_log_level in LOG_LEVEL_SEVERITY
                else self.config.default_log_level
            )
            return self.registry.subscription_manager.get_session_log_level(session_id, default=fallback)
        return current_log_level

    def _make_task_log_level_resolver(
        self,
        session_id: "str | None",
        owner_id: "str | None",
        fallback: "str | None",
    ) -> "Callable[[], Awaitable[str | None]] | None":
        """Build a live session log-level resolver for background and queued task executions."""
        if not self.config.logging or session_id is None:
            return None

        async def _resolve() -> "str | None":
            return await self._resolve_resumed_task_log_level(session_id, owner_id, fallback)

        return _resolve

    def _resolved_ui_mime_types(self) -> "list[str]":
        """Resolve advertised SEP-1865 MCP Apps UI MIME types in deterministic order."""
        if self.config.ui_mime_types is not None:
            return list(dict.fromkeys(mime for mime in self.config.ui_mime_types if mime))

        candidates: list[tuple[str, BaseRouteHandler, ResourceTemplate | None]] = [
            (_resource_uri(name, handler, self.config), handler, None)
            for name, handler in self.discovered_resources.items()
            if should_include_handler(name, handler_tags(handler), self.config)
        ]
        if self.registry is not None:
            candidates.extend(
                (entry.template, entry.handler, entry)
                for entry in self.registry.templates.values()
                if should_include_handler(entry.name, handler_tags(entry.handler), self.config)
            )

        advertised: list[str] = []
        for uri, handler, template_entry in candidates:
            explicit_mime = _explicit_resource_mime_type(handler, self.config)
            handler_mt = _handler_media_type(handler)
            resolved_mime = _resource_mime_type(handler, self.config, uri=uri)
            _, _, meta = resolve_descriptor_fields(
                handler,
                kind="resource",
                opt_keys=self.config.opt_keys,
                override_source=template_entry,
            )
            is_ui_resource = (
                uri.lower().startswith("ui://")
                or "profile=mcp-app" in resolved_mime.lower()
                or (meta is not None and isinstance(meta.get("ui"), Mapping))
            )
            if not is_ui_resource:
                continue
            if explicit_mime is not None:
                advertised.append(explicit_mime)
            elif handler_mt is not None and handler_mt not in {"application/json", "text/plain"}:
                advertised.append(handler_mt)
            else:
                advertised.append(UI_MIME_TYPE)

        if self.skill_catalog is not None:
            for skill in self.skill_catalog.preloaded_skills():
                if not self._should_include_skill(skill):
                    continue
                for skill_file in skill.files:
                    file_meta = (
                        skill_file.meta
                        if skill_file.meta is not None
                        else (skill.meta if skill_file.relative_path == "SKILL.md" else None)
                    )
                    file_mime = skill_file.mime_type
                    is_skill_ui = (
                        skill_file.uri.lower().startswith("ui://")
                        or "profile=mcp-app" in file_mime.lower()
                        or (file_meta is not None and isinstance(file_meta.get("ui"), Mapping))
                    )
                    if not is_skill_ui:
                        continue
                    advertised.append(file_mime if "profile=mcp-app" in file_mime.lower() else UI_MIME_TYPE)

        for name, tool_handler in sorted(self.discovered_tools.items()):
            if not should_include_handler(name, handler_tags(tool_handler), self.config):
                continue
            _, _, tool_meta = resolve_descriptor_fields(tool_handler, kind="tool", opt_keys=self.config.opt_keys)
            if tool_meta is not None and isinstance(tool_meta.get("ui"), Mapping):
                ui_meta = tool_meta["ui"]
                if name in A2UI_RESERVED_TOOLS and not (
                    isinstance(ui_meta.get("resourceUri"), str) and ui_meta["resourceUri"]
                ):
                    continue
                advertised.append(UI_MIME_TYPE)
                break

        return list(dict.fromkeys(advertised))

    def _has_a2ui_primitives(self) -> "bool":
        """Return whether any visible resource, template, tool, or config handler uses A2UI v1.0."""
        for name, handler in self.discovered_resources.items():
            if not should_include_handler(name, handler_tags(handler), self.config):
                continue
            uri = _resource_uri(name, handler, self.config)
            resolved_mime = _resource_mime_type(handler, self.config, uri=uri)
            if (
                uri.lower().startswith(A2UI_URI_SCHEME)
                or resolved_mime.split(";", 1)[0].strip().lower() == A2UI_MIME_TYPE
            ):
                return True

        if self.registry is not None:
            for entry in self.registry.templates.values():
                if not should_include_handler(entry.name, handler_tags(entry.handler), self.config):
                    continue
                resolved_mime = _resource_mime_type(entry.handler, self.config, uri=entry.template)
                if (
                    entry.template.lower().startswith(A2UI_URI_SCHEME)
                    or resolved_mime.split(";", 1)[0].strip().lower() == A2UI_MIME_TYPE
                ):
                    return True

        for name, tool_handler in self.discovered_tools.items():
            if not should_include_handler(name, handler_tags(tool_handler), self.config):
                continue
            if name in A2UI_RESERVED_TOOLS:
                return True
            _, _, tool_meta = resolve_descriptor_fields(tool_handler, kind="tool", opt_keys=self.config.opt_keys)
            if tool_meta is not None and isinstance(tool_meta.get(A2UI_EXTENSION), Mapping):
                return True

        a2ui_cfg = self.config.a2ui_config
        return bool(
            a2ui_cfg is not None
            and any(
                handler is not None
                for handler in (
                    a2ui_cfg.action_handler,
                    a2ui_cfg.error_handler,
                    a2ui_cfg.call_function_handler,
                    a2ui_cfg.function_response_handler,
                )
            )
        )

    def _resolved_a2ui_extension_capability(self) -> "dict[str, Any] | None":
        """Resolve the advertised `org.a2ui/ui` capability payload when A2UI is enabled or auto-detected."""
        a2ui_cfg = self.config.a2ui_config
        if a2ui_cfg is not None and a2ui_cfg.enabled is False:
            return None
        if not ((a2ui_cfg is not None and a2ui_cfg.enabled is True) or self._has_a2ui_primitives()):
            return None
        effective = a2ui_cfg or A2UIConfig()
        return {
            "agentCapabilities": {
                "supportedCatalogIds": list(effective.supported_catalog_ids),
                "acceptsInlineCatalogs": effective.accepts_inline_catalogs,
                "supportedVersions": list(effective.supported_versions),
            },
            "supportedCatalogIds": list(effective.supported_catalog_ids),
            "acceptsInlineCatalogs": effective.accepts_inline_catalogs,
        }

    def _should_include_skill(self, skill: "Skill") -> "bool":
        return should_include_handler(skill.name, set(skill.tags), self.config)

    async def _get_skill_prompt(
        self,
        prompt_name: "str",
        params: "dict[str, Any]",
        context: "MCPRequestContext",
        catalog: "SkillCatalog",
    ) -> "dict[str, Any]":
        if not isinstance(prompt_name, str) or not prompt_name:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Missing required param: 'name'"))
        skill_uri = f"{SKILL_URI_PREFIX}{prompt_name}/SKILL.md"
        token = _request_context.set(context)
        try:
            try:
                match = await catalog.get_file(context.request, skill_uri)
            except LookupError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {prompt_name}")
                ) from exc
            if match is None or not self._should_include_skill(match.skill):
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {prompt_name}")
                )
            prompt_args = params.get("arguments", {})
            if not isinstance(prompt_args, dict):
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message="Prompt arguments must be an object")
                )
            for arg_key, arg_val in prompt_args.items():
                if not isinstance(arg_val, str):
                    raise JSONRPCErrorException(
                        JSONRPCError(
                            code=INVALID_PARAMS,
                            message=f"Argument '{arg_key}' must be a string, got {type(arg_val).__name__}",
                        )
                    )
            if prompt_args:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Unknown prompt argument(s): {', '.join(sorted(prompt_args))}",
                    )
                )
            try:
                body = await catalog.read_file(context.request, match)
                text = body.decode("utf-8")
            except LookupError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {prompt_name}")
                ) from exc
            except SkillIntegrityError as exc:
                _logger.exception("Skill prompt integrity check failed: %s", prompt_name)
                raise JSONRPCErrorException(mcp_error_for_resource_read(exc)) from exc
            except UnicodeDecodeError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INTERNAL_ERROR, message=f"Skill prompt '{prompt_name}' is not valid UTF-8")
                ) from exc
            except OSError as exc:
                _logger.exception("Skill prompt read failed: %s", prompt_name)
                raise JSONRPCErrorException(
                    JSONRPCError(code=INTERNAL_ERROR, message=f"Failed to read skill prompt '{prompt_name}'")
                ) from exc
        finally:
            _request_context.reset(token)

        result: dict[str, Any] = {
            "description": match.skill.description,
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }
        if match.skill.meta:
            result["_meta"] = copy.deepcopy(dict(match.skill.meta))
        return result


def _require_tasks_capability(context: "MCPRequestContext") -> None:
    extensions = (context.client_capabilities or {}).get("extensions")
    if not isinstance(extensions, dict) or TASKS_EXTENSION not in extensions:
        raise JSONRPCErrorException(
            JSONRPCError(
                code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                message=f"The {TASKS_EXTENSION} client capability is required",
                data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
            )
        )


def _validate_subscription_uri(uri: "Any") -> "str":
    if not isinstance(uri, str) or not uri or any(ch.isspace() for ch in uri):
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Invalid or missing param: 'uri'"))
    scheme, sep, remainder = uri.partition(":")
    if not sep or not scheme or not remainder:
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Invalid or missing param: 'uri'"))
    return uri

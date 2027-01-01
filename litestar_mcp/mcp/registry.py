"""Central registry for MCP tools, resources, and prompts."""

import copy
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, get_type_hints

from litestar.handlers import BaseRouteHandler  # noqa: TC002

from litestar_mcp.core.schema_builder import cached_output_schema_for_handler, unwrap_root_object_schema
from litestar_mcp.mcp.completions import CompletionRegistration, CompletionRegistry
from litestar_mcp.mcp.content import PromptMessage
from litestar_mcp.mcp.ui.a2ui import A2UI_EXTENSION
from litestar_mcp.utils import (
    clean_icons,
    clean_meta,
    clean_title,
    get_handler_function,
    get_mcp_metadata,
    handler_tags,
    parse_template,
    render_description,
    should_include_handler,
)
from litestar_mcp.utils.handler_signature import (
    _is_context_or_connection_type,
    _parse_docstring_args,
    _read_raw_annotations,
    extract_advertised_handler_arguments,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from litestar import Request

    from litestar_mcp.core.sse import SubscriptionManager
    from litestar_mcp.mcp.config import MCPConfig, MCPOptKeys
    from litestar_mcp.mcp.providers import Provider
    from litestar_mcp.mcp.transforms import Transform, VersionKey
    from litestar_mcp.utils import Kind

__all__ = (
    "PromptRegistration",
    "Registry",
    "ResourceTemplate",
    "apply_prompt_instructions",
    "evaluate_subscription_authorizer",
    "infer_http_method_annotations",
    "is_model_visible_tool_meta",
    "resolve_descriptor_fields",
    "resolve_tool_annotations",
    "resolve_tool_output_schema",
)

_logger = logging.getLogger(__name__)
_TEntry = TypeVar("_TEntry")

_PROMPT_CONTENT_REQUIRED_KEYS: "dict[str, frozenset[str]]" = {
    "text": frozenset({"text"}),
    "image": frozenset({"data", "mimeType"}),
    "audio": frozenset({"data", "mimeType"}),
    "resource_link": frozenset({"uri", "name"}),
    "resource": frozenset({"resource"}),
}


def _normalize_version(version: "str | None") -> "str | None":
    """Validate and trim an optional primitive version string."""
    if version is None:
        return None
    raw_version: object = version
    if not isinstance(raw_version, str):
        msg = f"version must be a non-empty string, got {type(raw_version).__name__}"
        raise TypeError(msg)
    stripped = raw_version.strip()
    if not stripped:
        msg = "version must be a non-empty string"
        raise ValueError(msg)
    return stripped


def _version_rank(version: "str | None") -> "tuple[int, VersionKey, str]":
    """Compute a comparison rank placing `None` < opaque strings < valid SemVer strings."""
    empty_semver: VersionKey = (0, 0, 0, 0, ())
    if version is None:
        return (0, empty_semver, "")
    from litestar_mcp.mcp.transforms import parse_version_key

    try:
        parsed = parse_version_key(version)
    except ValueError:
        return (1, empty_semver, version)
    return (2, parsed, "")


def _select_active_version(
    versioned_bucket: "Mapping[tuple[str, str | None], _TEntry]",
    name: "str",
) -> "_TEntry | None":
    """Select the active registration for `name`, preferring the highest semantic version."""
    candidates = [(ver, entry) for (entry_name, ver), entry in versioned_bucket.items() if entry_name == name]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0][1]
    best_ver, best_entry = candidates[0]
    best_rank = _version_rank(best_ver)
    for ver, entry in candidates[1:]:
        rank = _version_rank(ver)
        if rank > best_rank:
            best_ver = ver
            best_entry = entry
            best_rank = rank
    return best_entry


def _sync_active_entry(
    flat_bucket: "dict[str, _TEntry]",
    versioned_bucket: "Mapping[tuple[str, str | None], _TEntry]",
    name: "str",
) -> "None":
    """Update `flat_bucket[name]` with the highest-ranked version currently in `versioned_bucket`."""
    active = _select_active_version(versioned_bucket, name)
    if active is not None:
        flat_bucket[name] = active


def _log_overwrite(kind_label: "str", name: "str", version: "str | None") -> "None":
    """Emit a warning when replacing an existing registration for `(name, version)`."""
    if version is None:
        _logger.warning("Overwriting existing %s registration: %s", kind_label, name)
    else:
        _logger.warning("Overwriting existing %s registration: %s (version=%s)", kind_label, name, version)


def _same_handler(left: "BaseRouteHandler", right: "BaseRouteHandler") -> "bool":
    """Return whether two Litestar handler objects wrap the same callable or bound controller method."""
    if left is right:
        return True
    fn_left = get_handler_function(left)
    fn_right = get_handler_function(right)
    return fn_left is fn_right or (
        getattr(fn_left, "__func__", None) is not None
        and getattr(fn_left, "__func__", None) is getattr(fn_right, "__func__", None)
        and type(getattr(fn_left, "__self__", None)) is type(getattr(fn_right, "__self__", None))
    )


@dataclass(frozen=True, slots=True)
class ResourceTemplate:
    """A declared RFC 6570 Level 1 URI template bound to a resource handler."""

    name: "str"
    """Logical resource name."""
    template: "str"
    """RFC 6570 Level 1 URI template string."""
    handler: "BaseRouteHandler"
    """Litestar route handler bound to the URI template."""
    title: "str | None" = None
    """Optional human-readable display title."""
    icons: "list[dict[str, Any]] | None" = field(default=None, hash=False)
    """Optional list of icon objects for UI display."""
    meta: "dict[str, Any] | None" = field(default=None, hash=False)
    """Optional MCP `_meta` descriptor mapping emitted in list and read responses."""
    version: "str | None" = None
    """Optional primitive version identifier."""

    def __post_init__(self) -> "None":
        object.__setattr__(self, "title", clean_title(self.title))
        object.__setattr__(self, "icons", clean_icons(self.icons))
        object.__setattr__(self, "meta", clean_meta(self.meta))
        object.__setattr__(self, "version", _normalize_version(self.version))


@dataclass(frozen=True, slots=True)
class PromptRegistration:
    """A registered MCP prompt — either a standalone callable or a route handler.

    Standalone prompts are plain (async) functions decorated with
    ``@mcp_prompt`` and passed to ``LitestarMCP(prompts=[...])``.

    Handler-based prompts are Litestar route handlers discovered via the
    ``mcp_prompt`` opt key, executed through the normal Litestar pipeline.
    """

    name: "str"
    """Unique prompt identifier used in `prompts/get`."""
    fn: "Callable[..., Any] | None" = None
    """The callable to invoke for standalone prompt functions."""
    handler: "BaseRouteHandler | None" = None
    """The Litestar route handler for handler-based prompts."""
    title: "str | None" = None
    """Optional human-readable display name."""
    description: "str | None" = None
    """Optional LLM-facing description."""
    arguments: "list[dict[str, Any]] | None" = field(default=None, hash=False)
    """Explicit argument definitions, or `None` to derive from the function or handler signature."""
    icons: "list[dict[str, Any]] | None" = field(default=None, hash=False)
    """Optional list of icon objects for UI display."""
    meta: "dict[str, Any] | None" = field(default=None, hash=False)
    """Optional MCP `_meta` descriptor mapping emitted in `prompts/list`."""
    instructions: "str | None" = None
    """Optional grounding instructions prepended to rendered prompt messages."""
    version: "str | None" = None
    """Optional primitive version identifier."""

    def __post_init__(self) -> "None":
        if self.fn is not None and self.handler is not None:
            msg = "PromptRegistration cannot have both fn and handler set"
            raise ValueError(msg)
        if self.fn is None and self.handler is None:
            msg = "PromptRegistration must have either fn or handler set"
            raise ValueError(msg)
        object.__setattr__(self, "title", clean_title(self.title))
        object.__setattr__(self, "icons", clean_icons(self.icons))
        object.__setattr__(self, "meta", clean_meta(self.meta))
        object.__setattr__(self, "version", _normalize_version(self.version))

    def get_arguments(self) -> "list[dict[str, Any]]":
        """Return prompt arguments, introspecting from signature if needed.

        When ``arguments`` was set explicitly, returns that list unchanged.

        For standalone prompts, walks ``inspect.signature(fn).parameters``
        (which transparently consults ``fn.__signature__`` when present and
        otherwise builds from ``fn.__code__`` / ``fn.__annotations__``).

        For handler-based prompts, walks the handler's parsed Litestar
        signature, filtering out DI dependencies and framework parameters
        (``request``, ``headers``, …) so the advertised shape matches what
        an MCP caller is expected to supply.

        Both paths enrich each entry with a Google-style docstring
        description when present.
        """
        if self.arguments is not None:
            return self.arguments
        if self.handler is not None:
            return extract_advertised_handler_arguments(self.handler)
        if self.fn is None:
            return []
        sig = inspect.signature(self.fn)
        try:
            hints = get_type_hints(self.fn, include_extras=True)
        except (NameError, TypeError, ValueError):
            hints = _read_raw_annotations(self.fn)
        doc_descriptions = _parse_docstring_args(getattr(self.fn, "__doc__", None))
        _skip = {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
        args: list[dict[str, Any]] = []
        for param_name, param in sig.parameters.items():
            if param.kind in _skip or param_name == "self":
                continue
            ann = hints.get(param_name, param.annotation)
            if ann is not inspect.Parameter.empty and _is_context_or_connection_type(ann):
                continue
            arg: dict[str, Any] = {"name": param_name}
            desc = doc_descriptions.get(param_name)
            if desc:
                arg["description"] = desc
            arg["required"] = param.default is inspect.Parameter.empty
            args.append(arg)
        return args


def evaluate_subscription_authorizer(
    authorizer: "Callable[[Request[Any, Any, Any], str], Awaitable[bool] | bool]",
    request: "Request[Any, Any, Any]",
    uri: "str",
) -> "Awaitable[bool]":
    """Evaluate a subscription authorizer fail-closed, returning ``False`` on any exception."""

    async def _run() -> "bool":
        try:
            outcome = authorizer(request, uri)
            return bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
        except Exception:
            _logger.warning("Subscription authorizer failed for %s; denying subscription", uri, exc_info=True)
            return False

    return _run()


def infer_http_method_annotations(handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Infer default MCP ``ToolAnnotations`` hints from a route handler's HTTP methods."""
    raw_methods = getattr(handler, "http_methods", None)
    if not raw_methods:
        single = getattr(handler, "http_method", None)
        raw_methods = {single} if single else set()
    iterable = raw_methods if isinstance(raw_methods, (set, frozenset, list, tuple)) else (raw_methods,)
    methods = {val.upper() for method in iterable if isinstance((val := getattr(method, "value", method)), str) and val}
    if not methods:
        return {}
    if methods <= {"GET", "HEAD", "QUERY"}:
        return {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
    if methods == {"PUT"}:
        return {"readOnlyHint": False, "idempotentHint": True}
    if methods == {"DELETE"}:
        return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}
    if methods <= {"POST", "PATCH"}:
        return {"readOnlyHint": False}
    return {}


def resolve_tool_annotations(
    handler: "BaseRouteHandler",
    metadata: "Mapping[str, Any]",
    config: "MCPConfig",
) -> "dict[str, Any]":
    """Resolve effective MCP ``ToolAnnotations`` for a route handler."""
    raw_opt = getattr(handler, "opt", None)
    handler_opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    opt_keys = config.opt_keys
    annotations: dict[str, Any] = {}
    if config.infer_http_method_annotations and not handler_opt.get("_mcp_synthesized_tool"):
        annotations.update(infer_http_method_annotations(handler))

    meta_annotations = metadata.get("annotations")
    if isinstance(meta_annotations, Mapping):
        annotations.update(meta_annotations)

    opt_annotations = handler_opt.get(opt_keys.annotations)
    if isinstance(opt_annotations, Mapping):
        annotations.update(opt_annotations)

    if metadata.get("read_only") is not None:
        annotations["readOnlyHint"] = bool(metadata["read_only"])

    opt_read_only = handler_opt.get(opt_keys.read_only)
    if opt_read_only is not None:
        annotations["readOnlyHint"] = bool(opt_read_only)

    if "scopes" in metadata and "scopes" not in annotations:
        annotations["scopes"] = list(metadata["scopes"])
    return annotations


def resolve_tool_output_schema(
    handler: "BaseRouteHandler",
    metadata: "Mapping[str, Any]",
    config: "MCPConfig",
    *,
    require_object_root: "bool" = False,
) -> "dict[str, Any] | None":
    """Resolve effective MCP ``outputSchema`` across ``handler.opt``, metadata, and ``MCPConfig``."""
    raw_opt = getattr(handler, "opt", None)
    handler_opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    opt_key = config.opt_keys.output_schema
    if opt_key in handler_opt and handler_opt[opt_key] is not None:
        policy: Any = handler_opt[opt_key]
    elif "output_schema" in metadata and metadata["output_schema"] is not None:
        policy = metadata["output_schema"]
    else:
        policy = config.auto_output_schema

    if policy is False or policy is None:
        return None
    if policy is True:
        schema = cached_output_schema_for_handler(handler)
        return copy.deepcopy(schema) if schema is not None else None
    if isinstance(policy, Mapping):
        resolved = unwrap_root_object_schema(copy.deepcopy(dict(policy)))
        if require_object_root and resolved.get("type") != "object":
            msg = "output_schema must resolve to root type 'object'"
            raise ValueError(msg)
        return resolved
    msg = f"Invalid output_schema policy of type {type(policy).__name__}"
    raise TypeError(msg)


def resolve_descriptor_fields(
    handler: "BaseRouteHandler",
    *,
    kind: "Kind",
    opt_keys: "MCPOptKeys",
    metadata: "Mapping[str, Any] | None" = None,
    override_source: "Any" = None,
    fallback_source: "Any" = None,
) -> "tuple[str | None, list[dict[str, Any]] | None, dict[str, Any] | None]":
    """Resolve normalized ``(title, icons, meta)`` descriptors with precedence across opt, overrides, and metadata."""
    fn = get_handler_function(handler)
    effective_meta = (
        metadata
        if metadata is not None
        else (get_mcp_metadata(handler, kind=kind) or get_mcp_metadata(fn, kind=kind) or {})
    )
    raw_opt = getattr(handler, "opt", None)
    handler_opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}

    title = (
        clean_title(handler_opt.get(opt_keys.for_field("title", kind)))
        or clean_title(getattr(override_source, "title", None))
        or clean_title(effective_meta.get("title"))
        or clean_title(getattr(fallback_source, "title", None))
    )
    icons = (
        clean_icons(handler_opt.get(opt_keys.for_field("icons", kind)))
        or clean_icons(getattr(override_source, "icons", None))
        or clean_icons(effective_meta.get("icons"))
        or clean_icons(getattr(fallback_source, "icons", None))
    )
    merged_meta: dict[str, Any] = {}
    for candidate in (
        clean_meta(getattr(fallback_source, "meta", None)),
        clean_meta(effective_meta.get("meta")),
        clean_meta(getattr(override_source, "meta", None)),
        clean_meta(handler_opt.get(opt_keys.for_field("meta", kind))),
    ):
        if candidate is not None:
            merged_meta.update(candidate)
    return title, icons, (merged_meta or None)


def _visibility_allows_model(namespace_meta: "Any") -> "bool":
    """Return whether a single UI metadata namespace allows model visibility."""
    if (
        not isinstance(namespace_meta, Mapping)
        or "visibility" not in namespace_meta
        or namespace_meta.get("visibility") is None
    ):
        return True
    visibility: Any = namespace_meta.get("visibility")
    if isinstance(visibility, str):
        return visibility == "model"
    if isinstance(visibility, Sequence) and not isinstance(visibility, (bytes, bytearray)):
        return "model" in visibility
    return False


def is_model_visible_tool_meta(meta: "Mapping[str, Any] | None", *, include_app_only: "bool" = False) -> "bool":
    """Return whether a tool descriptor is visible to models across SEP-1865 `_meta.ui` and A2UI `_meta["org.a2ui/ui"]`."""
    if include_app_only or not isinstance(meta, Mapping):
        return True
    return _visibility_allows_model(meta.get("ui")) and _visibility_allows_model(meta.get(A2UI_EXTENSION))


def _normalize_prompt_result(result: "Any") -> "list[dict[str, Any]]":
    """Normalize a prompt's return value to a list of PromptMessage dicts.

    * ``str`` → single user-role text message.
    * ``dict`` with a ``role`` key (presence-only, value not validated
      against the spec's ``user``/``assistant`` enumeration) and a
      ``content`` block recognised by `_PROMPT_CONTENT_REQUIRED_KEYS`
      is returned as-is, wrapped in a list.
    * ``list`` items follow the same dict rules.
    * Any other type — or any dict that doesn't look like a valid
      ``PromptMessage`` content block — is coerced to a user-role text
      message via ``str(item)`` with a ``warning`` log.

    The variant check covers the spec's ``text`` / ``image`` / ``audio`` /
    ``resource_link`` / ``resource`` content types: a content block missing
    only its outer ``role`` (e.g. an unwrapped image) is still recognised
    and not mangled into a stringified dict.
    """
    if isinstance(result, PromptMessage):
        return [result.to_mcp_dict()]
    if isinstance(result, str):
        return [{"role": "user", "content": {"type": "text", "text": result}}]
    if isinstance(result, dict):
        return [_coerce_prompt_message(result, index=None)]
    if isinstance(result, list):
        return [_coerce_prompt_message(item, index=i) for i, item in enumerate(result)]
    _logger.warning("Prompt returned unexpected type %s, coercing to string", type(result).__name__)
    return [{"role": "user", "content": {"type": "text", "text": str(result)}}]


def apply_prompt_instructions(messages: "list[dict[str, Any]]", instructions: "str | None") -> "list[dict[str, Any]]":
    """Prefix instructions to the first user text message, or prepend a user message when none exists."""
    if not instructions:
        return messages
    for index, message in enumerate(messages):
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, dict) and content.get("type") == "text":
            updated = dict(message)
            updated["content"] = {**content, "text": f"{instructions}\n\n{content['text']}"}
            return [*messages[:index], updated, *messages[index + 1 :]]
    return [{"role": "user", "content": {"type": "text", "text": instructions}}, *messages]


def _coerce_prompt_message(item: "Any", *, index: "int | None") -> "dict[str, Any]":
    """Coerce a single result element into a valid ``PromptMessage`` dict.

    Recognises:
      * PromptMessage instances (converted via to_mcp_dict).
      * Already-shaped messages (``role`` + ``content`` where ``content`` is
        a valid content block or list of content blocks).
      * Unwrapped content blocks (``type`` + variant-required keys) — wrapped
        in a ``user``-role envelope.
      * Anything else — stringified with a warning.
    """
    if isinstance(item, PromptMessage):
        return item.to_mcp_dict()

    if not isinstance(item, dict):
        _logger.warning(
            "Prompt result element %sis not a dict (%s), coercing to string",
            f"at index {index} " if index is not None else "",
            type(item).__name__,
        )
        return {"role": "user", "content": {"type": "text", "text": str(item)}}

    if "role" in item and "content" in item:
        content = item["content"]
        if _looks_like_content(content) or _looks_like_content_list(content):
            return item

    if _looks_like_content(item):
        return {"role": "user", "content": item}

    _logger.warning(
        "Prompt result element %sdid not match PromptMessage shape (keys=%s), coercing to string",
        f"at index {index} " if index is not None else "",
        list(item.keys()),
    )
    return {"role": "user", "content": {"type": "text", "text": str(item)}}


def _looks_like_content(value: "Any") -> "bool":
    """True when ``value`` is a dict matching a known content-block variant."""
    if not isinstance(value, dict):
        return False
    variant = value.get("type")
    required = _PROMPT_CONTENT_REQUIRED_KEYS.get(variant) if isinstance(variant, str) else None
    return required is not None and required.issubset(value.keys())


def _looks_like_content_list(value: "Any") -> "bool":
    """True when ``value`` is a non-empty list of valid content-block dicts."""
    return isinstance(value, list) and bool(value) and all(_looks_like_content(item) for item in value)


def resolve_prompt_description(registration: "PromptRegistration", config: "MCPConfig") -> "str | None":
    """Resolve the description string for a registered prompt.

    Handler-based prompts run through ``render_description`` so opt-key
    overrides, structured sections, and docstring fallbacks all apply
    consistently with tools and resources. Standalone prompts use the
    description captured at registration time (decorator value or
    ``fn.__doc__`` fallback) — there's no opt-key plumbing on a bare fn.
    """
    if registration.handler is not None:
        fn = get_handler_function(registration.handler)
        return render_description(
            registration.handler,
            fn,
            kind="prompt",
            fallback_name=registration.name,
            opt_keys=config.opt_keys,
        )
    return registration.description


def render_prompt_entry(registration: "PromptRegistration", config: "MCPConfig") -> "dict[str, Any]":
    """Build a Prompt entry dict for `prompts/list` and the server manifest.

    Single source of truth for the wire shape so route and manifest rendering
    stay aligned. Optional fields (`title`, `description`, `arguments`,
    `icons`, and `_meta`) are omitted when absent rather than emitted as `null`.
    """
    raw_opt = getattr(registration.handler, "opt", None) if registration.handler is not None else None
    handler_opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    opt_keys = config.opt_keys

    entry: dict[str, Any] = {"name": registration.name}
    title = clean_title(handler_opt.get(opt_keys.prompt_title)) or clean_title(registration.title)
    if title is not None:
        entry["title"] = title
    description = resolve_prompt_description(registration, config)
    if description is not None:
        entry["description"] = description
    arguments = registration.get_arguments()
    if arguments:
        entry["arguments"] = arguments
    icons = clean_icons(handler_opt.get(opt_keys.prompt_icons)) or clean_icons(registration.icons)
    if icons is not None:
        entry["icons"] = icons
    merged_meta: dict[str, Any] = {}
    reg_meta = clean_meta(registration.meta)
    if reg_meta is not None:
        merged_meta.update(reg_meta)
    opt_meta = clean_meta(handler_opt.get(opt_keys.prompt_meta))
    if opt_meta is not None:
        merged_meta.update(opt_meta)
    if merged_meta:
        entry["_meta"] = merged_meta
    return entry


def should_include_prompt(registration: "PromptRegistration", config: "MCPConfig") -> "bool":
    """Apply ``include/exclude_operations`` and tag filters to a prompt.

    Handler-based prompts get the full filter set (tags + name).
    Standalone (fn-based) prompts skip the tag filters — they have no
    handler tags to test — but ``include_operations`` /
    ``exclude_operations`` name filters still apply because they select
    by prompt name, which fn-based prompts have just like everything else.
    """
    if registration.handler is not None:
        return should_include_handler(registration.name, handler_tags(registration.handler), config)
    if config.exclude_operations and registration.name in config.exclude_operations:
        return False
    return not (config.include_operations and registration.name not in config.include_operations)


class Registry:
    """Central registry for MCP tools, resources, and prompts.

    This class decouples metadata storage and discovery from the route handlers themselves,
    avoiding issues with __slots__ or object mutation.

    Note:
        Tools and resources are stored as bare ``BaseRouteHandler`` values
        because every entry has a single underlying handler. Prompts use
        `PromptRegistration` instead — a prompt may originate from
        either a standalone ``@mcp_prompt`` callable *or* a route handler,
        so the dataclass carries the ``fn | handler`` union plus the
        per-prompt metadata (title, description, arguments, icons) that
        can't live on a bare callable.
    """

    def __init__(self) -> "None":
        """Initialize the registry."""
        self._tools: dict[str, BaseRouteHandler] = {}
        self._resources: dict[str, BaseRouteHandler] = {}
        self._templates: dict[str, ResourceTemplate] = {}
        self._prompts: dict[str, PromptRegistration] = {}
        self._completions: CompletionRegistry = CompletionRegistry()
        self._versioned_tools: dict[tuple[str, str | None], BaseRouteHandler] = {}
        self._versioned_resources: dict[tuple[str, str | None], BaseRouteHandler] = {}
        self._versioned_templates: dict[tuple[str, str | None], ResourceTemplate] = {}
        self._versioned_prompts: dict[tuple[str, str | None], PromptRegistration] = {}
        self._providers: list[Provider] = []
        self._transforms: list[Transform] = []
        self._subscription_manager: SubscriptionManager | None = None
        self._change_callbacks: list[Callable[[], None]] = []
        self._skills_list_changed_enabled: bool = True
        self._skills_expose_as_prompts: bool = False

    def configure_skill_notifications(self, *, list_changed: "bool", expose_as_prompts: "bool") -> "None":
        """Configure which list-changed notifications fire when skill catalogs change."""
        self._skills_list_changed_enabled = bool(list_changed)
        self._skills_expose_as_prompts = bool(expose_as_prompts)

    def register_change_callback(self, callback: "Callable[[], None]") -> "None":
        """Register a callback to be invoked when the registry changes.

        Args:
            callback: The callback function.
        """
        self._change_callbacks.append(callback)

    def unregister_change_callback(self, callback: "Callable[[], None]") -> "None":
        """Unregister a change callback.

        Args:
            callback: The callback function to remove.
        """
        if callback in self._change_callbacks:
            self._change_callbacks.remove(callback)

    def _trigger_change(self) -> "None":
        """Invoke all registered change callbacks."""
        _logger.debug("Triggering change callbacks, count: %d", len(self._change_callbacks))
        for callback in self._change_callbacks:
            _logger.debug(
                "Invoking callback: %s", callback.__name__ if hasattr(callback, "__name__") else str(callback)
            )
            callback()

    def set_subscription_manager(self, manager: "SubscriptionManager") -> "None":
        """Set the subscription manager for notifications."""
        self._subscription_manager = manager

    @property
    def has_subscription_manager(self) -> "bool":
        """Return whether a subscription manager has been configured on this registry."""
        return self._subscription_manager is not None

    @property
    def subscription_manager(self) -> "SubscriptionManager":
        """Return the configured subscription manager."""
        if self._subscription_manager is None:
            msg = "Subscription manager has not been configured"
            raise RuntimeError(msg)
        return self._subscription_manager

    @property
    def tools(self) -> "dict[str, BaseRouteHandler]":
        """Get registered tools."""
        return self._tools

    @property
    def versioned_tools(self) -> "dict[tuple[str, str | None], BaseRouteHandler]":
        """Get all registered tool versions keyed by `(name, version)`."""
        return self._versioned_tools

    @property
    def resources(self) -> "dict[str, BaseRouteHandler]":
        """Get registered resources."""
        return self._resources

    @property
    def versioned_resources(self) -> "dict[tuple[str, str | None], BaseRouteHandler]":
        """Get all registered resource versions keyed by `(name, version)`."""
        return self._versioned_resources

    @property
    def versioned_templates(self) -> "dict[tuple[str, str | None], ResourceTemplate]":
        """Get all registered resource template versions keyed by `(name, version)`."""
        return self._versioned_templates

    @property
    def versioned_prompts(self) -> "dict[tuple[str, str | None], PromptRegistration]":
        """Get all registered prompt versions keyed by `(name, version)`."""
        return self._versioned_prompts

    @property
    def providers(self) -> "tuple[Provider, ...]":
        """Get registered providers in composition order."""
        return tuple(self._providers)

    @property
    def transforms(self) -> "tuple[Transform, ...]":
        """Get registered transforms in inner-to-outer order."""
        return tuple(self._transforms)

    @property
    def has_pipeline(self) -> "bool":
        """Return whether provider/transform composition or versioned primitive dispatch is active."""
        if self._providers or self._transforms:
            return True
        return (
            any(version is not None for _, version in self._versioned_tools)
            or any(version is not None for _, version in self._versioned_resources)
            or any(version is not None for _, version in self._versioned_templates)
            or any(version is not None for _, version in self._versioned_prompts)
        )

    def add_provider(self, provider: "Provider") -> "None":
        """Register an additional MCP `Provider` and notify change listeners.

        Args:
            provider: Object satisfying the `Provider` protocol.

        Raises:
            TypeError: If `provider` does not satisfy the `Provider` protocol.
        """
        from litestar_mcp.mcp.providers import Provider

        raw_provider: object = provider
        if not isinstance(raw_provider, Provider):
            msg = f"provider must satisfy the Provider protocol, got {type(raw_provider).__name__}"
            raise TypeError(msg)
        self._providers.append(raw_provider)
        self._trigger_change()

    def remove_provider(self, provider: "Provider") -> "bool":
        """Remove a registered `Provider` and notify change listeners if removed.

        Args:
            provider: The provider instance to remove.

        Returns:
            `True` if the provider was present and removed, `False` otherwise.
        """
        for index, existing in enumerate(self._providers):
            if existing is provider:
                del self._providers[index]
                self._trigger_change()
                return True
        if provider in self._providers:
            self._providers.remove(provider)
            self._trigger_change()
            return True
        return False

    def add_transform(self, transform: "Transform") -> "None":
        """Register an additional MCP `Transform` and notify change listeners.

        Args:
            transform: Object satisfying the `Transform` protocol.

        Raises:
            TypeError: If `transform` does not satisfy the `Transform` protocol.
        """
        from litestar_mcp.mcp.transforms import Transform

        raw_transform: object = transform
        if not isinstance(raw_transform, Transform):
            msg = f"transform must satisfy the Transform protocol, got {type(raw_transform).__name__}"
            raise TypeError(msg)
        self._transforms.append(raw_transform)
        self._trigger_change()

    def remove_transform(self, transform: "Transform") -> "bool":
        """Remove a registered `Transform` and notify change listeners if removed.

        Args:
            transform: The transform instance to remove.

        Returns:
            `True` if the transform was present and removed, `False` otherwise.
        """
        for index, existing in enumerate(self._transforms):
            if existing is transform:
                del self._transforms[index]
                self._trigger_change()
                return True
        if transform in self._transforms:
            self._transforms.remove(transform)
            self._trigger_change()
            return True
        return False

    def resolve_versioned_tool(
        self,
        name: "str",
        version: "str | None" = None,
        *,
        exact_version: "bool" = False,
    ) -> "BaseRouteHandler | None":
        """Resolve a registered tool handler by logical name and optional version.

        Args:
            name: Logical tool name.
            version: Optional version identifier. When provided, only the exact
                `(name, version)` entry matches.
            exact_version: When `True` and `version` is `None`, match only the
                unversioned `(name, None)` entry without falling back.

        Returns:
            Matching `BaseRouteHandler` or `None` when not registered.
        """
        if version is not None or exact_version:
            return self._versioned_tools.get((name, _normalize_version(version)))
        return self._tools.get(name)

    def resolve_versioned_resource(
        self,
        name: "str",
        version: "str | None" = None,
        *,
        exact_version: "bool" = False,
    ) -> "BaseRouteHandler | None":
        """Resolve a registered resource handler by logical name and optional version.

        Args:
            name: Logical resource name.
            version: Optional version identifier. When provided, only the exact
                `(name, version)` entry matches.
            exact_version: When `True` and `version` is `None`, match only the
                unversioned `(name, None)` entry without falling back.

        Returns:
            Matching `BaseRouteHandler` or `None` when not registered.
        """
        if version is not None or exact_version:
            return self._versioned_resources.get((name, _normalize_version(version)))
        return self._resources.get(name)

    def resolve_versioned_template(
        self,
        name: "str",
        version: "str | None" = None,
        *,
        exact_version: "bool" = False,
    ) -> "ResourceTemplate | None":
        """Resolve a registered resource template by logical name and optional version.

        Args:
            name: Logical resource template name.
            version: Optional version identifier. When provided, only the exact
                `(name, version)` entry matches.
            exact_version: When `True` and `version` is `None`, match only the
                unversioned `(name, None)` entry without falling back.

        Returns:
            Matching `ResourceTemplate` or `None` when not registered.
        """
        if version is not None or exact_version:
            return self._versioned_templates.get((name, _normalize_version(version)))
        return self._templates.get(name)

    def resolve_versioned_prompt(
        self,
        name: "str",
        version: "str | None" = None,
        *,
        exact_version: "bool" = False,
    ) -> "PromptRegistration | None":
        """Resolve a registered prompt by logical name and optional version.

        Args:
            name: Logical prompt name.
            version: Optional version identifier. When provided, only the exact
                `(name, version)` entry matches.
            exact_version: When `True` and `version` is `None`, match only the
                unversioned `(name, None)` entry without falling back.

        Returns:
            Matching `PromptRegistration` or `None` when not registered.
        """
        if version is not None or exact_version:
            return self._versioned_prompts.get((name, _normalize_version(version)))
        return self._prompts.get(name)

    def _register_handler(
        self,
        flat_bucket: "dict[str, BaseRouteHandler]",
        versioned_bucket: "dict[tuple[str, str | None], BaseRouteHandler]",
        kind_label: "str",
        name: "str",
        handler: "BaseRouteHandler",
        *,
        version: "str | None" = None,
    ) -> "None":
        normalized_version = _normalize_version(version)
        key = (name, normalized_version)
        existing = versioned_bucket.get(key)
        if existing is not None and _same_handler(existing, handler):
            versioned_bucket[key] = handler
            _sync_active_entry(flat_bucket, versioned_bucket, name)
            return
        if existing is not None:
            _log_overwrite(kind_label, name, normalized_version)
        versioned_bucket[key] = handler
        _sync_active_entry(flat_bucket, versioned_bucket, name)
        self._trigger_change()

    def register_tool(
        self,
        name: "str",
        handler: "BaseRouteHandler",
        *,
        version: "str | None" = None,
    ) -> "None":
        """Register a tool.

        Args:
            name: The tool name.
            handler: The route handler.
            version: Optional primitive version identifier.
        """
        self._register_handler(self._tools, self._versioned_tools, "tool", name, handler, version=version)

    def register_resource(
        self,
        name: "str",
        handler: "BaseRouteHandler",
        *,
        version: "str | None" = None,
    ) -> "None":
        """Register a resource.

        Args:
            name: The resource name.
            handler: The route handler.
            version: Optional primitive version identifier.
        """
        self._register_handler(self._resources, self._versioned_resources, "resource", name, handler, version=version)

    @property
    def templates(self) -> "dict[str, ResourceTemplate]":
        """Get registered resource templates, keyed by resource name."""
        return self._templates

    def register_resource_template(
        self,
        name: "str",
        handler: "BaseRouteHandler",
        template: "str",
        *,
        title: "str | None" = None,
        icons: "list[dict[str, Any]] | None" = None,
        meta: "dict[str, Any] | None" = None,
        version: "str | None" = None,
    ) -> "None":
        """Register an RFC 6570 Level 1 URI template for a resource.

        Args:
            name: The resource name (same key as `register_resource`).
            handler: The route handler bound to the template.
            template: The URI template string. Validated at registration;
                invalid templates raise `ValueError`.
            title: Optional human-readable display title.
            icons: Optional list of icon objects for UI display.
            meta: Optional MCP `_meta` descriptor mapping.
            version: Optional primitive version identifier.
        """
        parse_template(template)
        normalized_version = _normalize_version(version)
        cleaned_title = clean_title(title)
        cleaned_icons = clean_icons(icons)
        cleaned_meta = clean_meta(meta)
        key = (name, normalized_version)
        existing = self._versioned_templates.get(key)
        if existing is not None and _same_handler(existing.handler, handler) and existing.template == template:
            merged_meta: dict[str, Any] = {}
            if existing.meta:
                merged_meta.update(copy.deepcopy(existing.meta))
            if cleaned_meta:
                merged_meta.update(cleaned_meta)
            self._versioned_templates[key] = ResourceTemplate(
                name=name,
                template=template,
                handler=handler,
                title=cleaned_title or existing.title,
                icons=cleaned_icons or existing.icons,
                meta=merged_meta or None,
                version=normalized_version,
            )
            _sync_active_entry(self._templates, self._versioned_templates, name)
            return
        if existing is not None:
            _log_overwrite("resource template", name, normalized_version)
        self._versioned_templates[key] = ResourceTemplate(
            name=name,
            template=template,
            handler=handler,
            title=cleaned_title,
            icons=cleaned_icons,
            meta=cleaned_meta,
            version=normalized_version,
        )
        _sync_active_entry(self._templates, self._versioned_templates, name)
        self._trigger_change()

    @property
    def prompts(self) -> "dict[str, PromptRegistration]":
        """Get registered prompts."""
        return self._prompts

    @property
    def completions(self) -> "CompletionRegistry":
        """Get the completion handler registry."""
        return self._completions

    def register_completion(
        self,
        handler: "CompletionRegistration | Callable[..., Any]",
        *,
        prompt: "str | None" = None,
        resource_template: "str | None" = None,
        argument: "str | None" = None,
        dependencies: "Mapping[str, Any] | None" = None,
    ) -> "tuple[CompletionRegistration, ...]":
        """Register a completion callback or decorated callable and notify listeners.

        Args:
            handler: Callable, `@mcp_completion`-decorated callable, or `CompletionRegistration`.
            prompt: Optional prompt name to scope completions to.
            resource_template: Optional resource template URI to scope completions to.
            argument: Optional argument name within `prompt` or `resource_template`.
            dependencies: Optional explicit dependency overrides bound to the handler.

        Returns:
            Tuple of created `CompletionRegistration` entries.
        """
        registrations = self._completions.register(
            handler,
            prompt=prompt,
            resource_template=resource_template,
            argument=argument,
            dependencies=dependencies,
        )
        self._trigger_change()
        return registrations

    def register_prompt(
        self,
        name: "str",
        fn: "Callable[..., Any]",
        *,
        title: "str | None" = None,
        description: "str | None" = None,
        arguments: "list[dict[str, Any]] | None" = None,
        icons: "list[dict[str, Any]] | None" = None,
        meta: "dict[str, Any] | None" = None,
        version: "str | None" = None,
    ) -> "None":
        """Register a standalone prompt function.

        Args:
            name: Unique prompt identifier.
            fn: The callable to invoke on `prompts/get`.
            title: Optional human-readable display name.
            description: Optional description. Falls back to `fn.__doc__`.
            arguments: Explicit argument definitions. When `None`, derived
                from the function signature.
            icons: Optional list of icon objects for UI display.
            meta: Optional MCP `_meta` descriptor mapping emitted in `prompts/list`.
            version: Optional primitive version identifier.
        """
        normalized_version = _normalize_version(version)
        key = (name, normalized_version)
        desc = description
        if desc is None:
            doc = getattr(fn, "__doc__", None)
            if isinstance(doc, str) and doc.strip():
                desc = doc.strip()
        cleaned_title = clean_title(title)
        cleaned_icons = clean_icons(icons)
        cleaned_meta = clean_meta(meta)
        existing = self._versioned_prompts.get(key)
        if existing is not None and existing.fn is fn:
            keep_meta: dict[str, Any] = {}
            if existing.meta:
                keep_meta.update(copy.deepcopy(existing.meta))
            if cleaned_meta:
                keep_meta.update(cleaned_meta)
            self._versioned_prompts[key] = PromptRegistration(
                name=name,
                fn=fn,
                title=cleaned_title or existing.title,
                description=desc if desc is not None else existing.description,
                arguments=arguments if arguments is not None else existing.arguments,
                icons=cleaned_icons or existing.icons,
                meta=keep_meta or None,
                version=normalized_version,
            )
            _sync_active_entry(self._prompts, self._versioned_prompts, name)
            return
        if existing is not None:
            _log_overwrite("prompt", name, normalized_version)
        self._versioned_prompts[key] = PromptRegistration(
            name=name,
            fn=fn,
            title=cleaned_title,
            description=desc,
            arguments=arguments,
            icons=cleaned_icons,
            meta=cleaned_meta,
            version=normalized_version,
        )
        _sync_active_entry(self._prompts, self._versioned_prompts, name)
        self._trigger_change()

    def register_prompt_handler(
        self,
        name: "str",
        handler: "BaseRouteHandler",
        *,
        title: "str | None" = None,
        description: "str | None" = None,
        arguments: "list[dict[str, Any]] | None" = None,
        icons: "list[dict[str, Any]] | None" = None,
        meta: "dict[str, Any] | None" = None,
        instructions: "str | None" = None,
        version: "str | None" = None,
    ) -> "None":
        """Register a route-handler-based prompt.

        Storage only — runtime dispatch and the `messages`-passthrough vs.
        normalize-on-return decision live in
        `litestar_mcp.mcp.service.MCPHandlerService.prompts_get`. This function captures
        the handler reference plus any explicit overrides so the registry can
        render `prompts/list` entries without executing the handler.

        Args:
            name: Unique prompt identifier.
            handler: The Litestar route handler.
            title: Optional human-readable display name.
            description: Optional description.
            arguments: Explicit argument definitions. When `None`, arguments
                are introspected from the handler's parsed signature at
                `prompts/list` render time (DI- and framework-injected
                parameters filtered out). Pass `[]` to advertise no arguments
                explicitly.
            icons: Optional list of icon objects for UI display.
            meta: Optional MCP `_meta` descriptor mapping emitted in `prompts/list`.
            instructions: Grounding instructions prepended to prompt output.
            version: Optional primitive version identifier.
        """
        fn = get_handler_function(handler)
        metadata = get_mcp_metadata(handler, kind="prompt") or get_mcp_metadata(fn, kind="prompt") or {}
        desc = description if description is not None else metadata.get("description")
        resolved_title = clean_title(title) or clean_title(metadata.get("title"))
        resolved_icons = clean_icons(icons) or clean_icons(metadata.get("icons"))
        resolved_version = _normalize_version(version if version is not None else metadata.get("version"))
        merged_meta: dict[str, Any] = {}
        dec_meta = clean_meta(metadata.get("meta"))
        if dec_meta is not None:
            merged_meta.update(dec_meta)
        explicit_meta = clean_meta(meta)
        if explicit_meta is not None:
            merged_meta.update(explicit_meta)
        final_meta = merged_meta or None

        key = (name, resolved_version)
        existing = self._versioned_prompts.get(key)
        if existing is not None and existing.handler is not None and _same_handler(existing.handler, handler):
            keep_meta: dict[str, Any] = {}
            if existing.meta:
                keep_meta.update(copy.deepcopy(existing.meta))
            if final_meta:
                keep_meta.update(final_meta)
            self._versioned_prompts[key] = PromptRegistration(
                name=name,
                handler=handler,
                title=resolved_title or existing.title,
                description=desc if desc is not None else existing.description,
                arguments=arguments if arguments is not None else existing.arguments,
                icons=resolved_icons or existing.icons,
                meta=keep_meta or None,
                instructions=instructions if instructions is not None else existing.instructions,
                version=resolved_version,
            )
            _sync_active_entry(self._prompts, self._versioned_prompts, name)
            return
        if existing is not None:
            _log_overwrite("prompt", name, resolved_version)
        self._versioned_prompts[key] = PromptRegistration(
            name=name,
            handler=handler,
            title=resolved_title,
            description=desc,
            arguments=arguments if arguments is not None else metadata.get("arguments"),
            icons=resolved_icons,
            meta=final_meta,
            instructions=instructions,
            version=resolved_version,
        )
        _sync_active_entry(self._prompts, self._versioned_prompts, name)
        self._trigger_change()

    async def publish_notification(
        self,
        method: "str",
        params: "dict[str, Any]",
        *,
        owner_id: "str | None" = None,
        session_id: "str | None" = None,
        strict_owner: "bool" = False,
        strict_session: "bool" = False,
    ) -> "None":
        """Publish a JSON-RPC 2.0 notification to connected clients.

        Args:
            method: The notification method (e.g., `notifications/resources/updated`).
            params: The notification parameters.
            owner_id: Optional authenticated owner identifier restricting delivery to matching streams.
            session_id: Optional session identifier restricting delivery to streams bound to that session.
            strict_owner: Require exact `stream.owner_id == owner_id` equality including `None`.
            strict_session: Require exact session binding or stateless `subscriptions/listen` delivery.
        """
        if self._subscription_manager is not None:
            kwargs: dict[str, Any] = {}
            if owner_id is not None:
                kwargs["owner_id"] = owner_id
            if session_id is not None:
                kwargs["session_id"] = session_id
            if strict_owner:
                kwargs["strict_owner"] = True
            if strict_session:
                kwargs["strict_session"] = True
            await self._subscription_manager.publish(method, params, **kwargs)

    async def notify_resource_updated(self, uri: "str", *, owner_id: "str | None" = None) -> "None":
        """Notify clients that a resource has been updated.

        Args:
            uri: The URI of the updated resource.
            owner_id: Optional authenticated owner identifier restricting delivery to matching streams.
        """
        await self.publish_notification("notifications/resources/updated", {"uri": uri}, owner_id=owner_id)

    async def notify_resources_list_changed(self) -> "None":
        """Notify clients that the resource list has changed."""
        await self.publish_notification("notifications/resources/list_changed", {})

    async def notify_tools_list_changed(self) -> "None":
        """Notify clients that the tool list has changed."""
        await self.publish_notification("notifications/tools/list_changed", {})

    async def notify_prompts_list_changed(self) -> "None":
        """Notify clients that the prompt list has changed."""
        await self.publish_notification("notifications/prompts/list_changed", {})

    async def notify_skills_list_changed(self) -> "None":
        """Notify clients that the skill catalog and derived resource or prompt projections have changed."""
        if self._skills_list_changed_enabled:
            await self.publish_notification("notifications/skills/list_changed", {})
        await self.publish_notification("notifications/resources/list_changed", {})
        if self._skills_expose_as_prompts:
            await self.publish_notification("notifications/prompts/list_changed", {})

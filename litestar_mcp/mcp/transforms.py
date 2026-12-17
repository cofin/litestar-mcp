"""Composable, reversible MCP transforms for tools, resources, templates, and prompts."""

import copy
import importlib
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, runtime_checkable

import msgspec

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.mcp.providers import (
    VERSION_META_KEY,
    PromptDescriptor,
    ResourceDescriptor,
    ResourceTemplateDescriptor,
    ToolDescriptor,
)
from litestar_mcp.utils import match_uri

if TYPE_CHECKING:
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "BaseTransform",
    "Namespace",
    "PipelineCatalog",
    "PrimitiveKind",
    "PromptGetNext",
    "PromptGetTerminal",
    "ResourceReadNext",
    "ResourceReadTerminal",
    "ToolCallNext",
    "ToolCallTerminal",
    "ToolTransform",
    "Transform",
    "VersionFilter",
    "VersionKey",
    "Visibility",
    "VisibilityPredicate",
    "apply_prompt_transforms",
    "apply_resource_transforms",
    "apply_template_transforms",
    "apply_tool_transforms",
    "parse_version_key",
    "run_prompt_get_pipeline",
    "run_resource_read_pipeline",
    "run_tool_call_pipeline",
)

_logger = logging.getLogger(__name__)
_NAMESPACE_PREFIX_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SEMVER_RE = re.compile(
    r"\A"
    r"(?P<major>0|[1-9]\d*)"
    r"(?:\.(?P<minor>0|[1-9]\d*)(?:\.(?P<patch>0|[1-9]\d*))?)?"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"\Z"
)
_LAZY_CODEMODE_EXPORTS: frozenset[str] = frozenset({"CodeMode", "CodeModeConfig", "CodeModeError"})

PrimitiveKind = Literal["tool", "resource", "resource_template", "prompt"]
ToolCallNext = Callable[[str, dict[str, Any], "MCPRequestContext | None"], Awaitable[dict[str, Any]]]
ResourceReadNext = Callable[[str, "MCPRequestContext | None"], Awaitable[dict[str, Any]]]
PromptGetNext = Callable[[str, dict[str, str], "MCPRequestContext | None"], Awaitable[dict[str, Any]]]
ToolCallTerminal = Callable[
    [str, dict[str, Any], "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
ResourceReadTerminal = Callable[
    [str, "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
PromptGetTerminal = Callable[
    [str, dict[str, str], "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
VersionKey = tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]
_TDesc = TypeVar("_TDesc", ToolDescriptor, ResourceDescriptor, ResourceTemplateDescriptor, PromptDescriptor)


def parse_version_key(version: "str") -> "VersionKey":
    """Parse a SemVer string into a totally ordered comparison key.

    Supports `major[.minor[.patch]][-prerelease][+build]`, ignoring `+build`
    metadata, padding omitted minor/patch components with `0`, and ordering
    stable releases strictly above prereleases.

    Args:
        version: Candidate SemVer version string.

    Returns:
        Comparable tuple key suitable for ordering and equality checks.

    Raises:
        TypeError: If `version` is not a string.
        ValueError: If `version` is not a valid SemVer string.
    """
    raw_version: Any = version
    if not isinstance(raw_version, str):
        msg = f"Version must be a string, got {type(raw_version).__name__}"
        raise TypeError(msg)
    match = _SEMVER_RE.match(raw_version)
    if match is None:
        msg = f"Invalid semantic version string: {version!r}"
        raise ValueError(msg)

    major = int(match.group("major"))
    minor_str = match.group("minor")
    patch_str = match.group("patch")
    minor = int(minor_str) if minor_str is not None else 0
    patch = int(patch_str) if patch_str is not None else 0

    raw_pre = match.group("prerelease")
    if raw_pre is None:
        return (major, minor, patch, 1, ())

    pre_parts: list[tuple[int, int, str]] = []
    for part in raw_pre.split("."):
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                msg = f"Numeric prerelease identifier cannot have leading zeros: {version!r}"
                raise ValueError(msg)
            pre_parts.append((0, int(part), ""))
        else:
            pre_parts.append((1, 0, part))
    return (major, minor, patch, 0, tuple(pre_parts))


def _version_rank(version: "str | None") -> "tuple[int, VersionKey, str]":
    """Compute a comparison rank placing `None` < opaque strings < valid SemVer strings."""
    empty_semver: VersionKey = (0, 0, 0, 0, ())
    if version is None:
        return (0, empty_semver, "")
    try:
        parsed = parse_version_key(version)
    except ValueError:
        return (1, empty_semver, version)
    return (2, parsed, "")


def _safe_match_uri(template: "str", uri: "str") -> "bool":
    """Return `True` when `uri` matches RFC 6570 `template`, suppressing template syntax errors."""
    try:
        return match_uri(template, uri) is not None
    except ValueError:
        return False


def _deep_merge_dicts(base: "Mapping[str, Any]", override: "Mapping[str, Any]") -> "dict[str, Any]":
    """Return a deep copy of `base` recursively merged with `override`."""
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dicts(existing, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _descriptor_identifier(kind: "PrimitiveKind", descriptor: "Any") -> "str":
    """Extract the primary human-readable identifier for logging a descriptor."""
    if kind == "resource":
        uri = getattr(descriptor, "uri", None)
        if isinstance(uri, str):
            return uri
    if kind == "resource_template":
        template = getattr(descriptor, "uri_template", None)
        if isinstance(template, str):
            return template
    name = getattr(descriptor, "name", None)
    return name if isinstance(name, str) else repr(descriptor)


def _descriptor_names(descriptor: "Any") -> "tuple[str, ...]":
    """Return all identifier strings (`name`, `uri`, `uri_template`) present on `descriptor`."""
    found: list[str] = []
    for attr in ("name", "uri", "uri_template"):
        value = getattr(descriptor, attr, None)
        if isinstance(value, str) and value:
            found.append(value)
    return tuple(found)


def _extract_requested_version(
    context: "MCPRequestContext | None",
    catalog: "PipelineCatalog | None",
    *,
    validate_semver: "bool",
) -> "tuple[str | None, bool]":
    """Read an explicit requested version from `catalog` or `context.meta`."""
    if catalog is not None and catalog.has_selected_version:
        selected = catalog.selected_version
        if selected is None:
            return None, True
        if validate_semver:
            try:
                parse_version_key(selected)
            except ValueError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message=f"Invalid version selection: {selected!r}")
                ) from exc
        return selected, True

    if context is not None and isinstance(context.meta, Mapping) and VERSION_META_KEY in context.meta:
        raw_version = context.meta[VERSION_META_KEY]
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INVALID_PARAMS,
                    message=f"Invalid {VERSION_META_KEY!r} metadata: expected a non-empty string",
                )
            )
        if validate_semver:
            try:
                parse_version_key(raw_version)
            except ValueError as exc:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Invalid {VERSION_META_KEY!r} semver value: {raw_version!r}",
                    )
                ) from exc
        return raw_version, True

    return None, False


def _pick_highest_candidate(candidates: "Sequence[_TDesc]") -> "_TDesc":
    """Return the highest-versioned candidate, preserving first-seen precedence on ties."""
    winner = candidates[0]
    winner_rank = _version_rank(winner.version)
    for candidate in candidates[1:]:
        candidate_rank = _version_rank(candidate.version)
        if candidate_rank > winner_rank:
            winner = candidate
            winner_rank = candidate_rank
    return winner


def _validate_string_collection(values: "Collection[str] | None", param_name: "str") -> "frozenset[str] | None":
    """Validate an optional string collection parameter, rejecting bare `str` or `bytes`."""
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        msg = f"{param_name} must be a collection of strings, not {type(values).__name__}"
        raise TypeError(msg)
    normalized: list[str] = []
    for raw_item in values:
        item: Any = raw_item
        if not isinstance(item, str):
            msg = f"{param_name} entries must be strings, got {type(item).__name__}"
            raise TypeError(msg)
        normalized.append(item)
    return frozenset(normalized)


class PipelineCatalog:
    """Request-scoped lazy descriptor view and per-call version channel for one transform layer."""

    __slots__ = (
        "_has_selected_version",
        "_list_prompts",
        "_list_resource_templates",
        "_list_resources",
        "_list_tools",
        "_selected_version",
    )

    def __init__(
        self,
        *,
        list_tools: "Callable[[], Awaitable[Sequence[ToolDescriptor]]] | None" = None,
        list_resources: "Callable[[], Awaitable[Sequence[ResourceDescriptor]]] | None" = None,
        list_resource_templates: "Callable[[], Awaitable[Sequence[ResourceTemplateDescriptor]]] | None" = None,
        list_prompts: "Callable[[], Awaitable[Sequence[PromptDescriptor]]] | None" = None,
        selected_version: "str | None" = None,
        has_selected_version: "bool" = False,
    ) -> "None":
        """Initialize a layer-bound `PipelineCatalog` for one invocation frame."""
        self._list_tools = list_tools
        self._list_resources = list_resources
        self._list_resource_templates = list_resource_templates
        self._list_prompts = list_prompts
        self._selected_version = selected_version
        self._has_selected_version = has_selected_version or (selected_version is not None)

    async def list_tools(self) -> "list[ToolDescriptor]":
        """Return tool descriptors visible to this transform layer."""
        if self._list_tools is None:
            return []
        return list(await self._list_tools())

    async def list_resources(self) -> "list[ResourceDescriptor]":
        """Return static resource descriptors visible to this transform layer."""
        if self._list_resources is None:
            return []
        return list(await self._list_resources())

    async def list_resource_templates(self) -> "list[ResourceTemplateDescriptor]":
        """Return resource URI template descriptors visible to this transform layer."""
        if self._list_resource_templates is None:
            return []
        return list(await self._list_resource_templates())

    async def list_prompts(self) -> "list[PromptDescriptor]":
        """Return prompt descriptors visible to this transform layer."""
        if self._list_prompts is None:
            return []
        return list(await self._list_prompts())

    @property
    def selected_version(self) -> "str | None":
        """Resolved version selected for the active invocation frame, if any."""
        return self._selected_version

    @property
    def has_selected_version(self) -> "bool":
        """Whether a transform has explicitly selected a version (including `None` for unversioned)."""
        return self._has_selected_version

    def select_version(self, version: "str | None") -> "None":
        """Record the resolved version for this invocation frame."""
        self._selected_version = version
        self._has_selected_version = True


@runtime_checkable
class Transform(Protocol):
    """Reversible transform applied across MCP list and invocation phases."""

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Transform tool descriptors during `tools/list`."""
        ...

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Intercept a `tools/call` invocation and delegate to `call_next`."""
        ...

    async def transform_resources(
        self, resources: "Sequence[ResourceDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceDescriptor]":
        """Transform static resource descriptors during `resources/list`."""
        ...

    async def transform_resource_templates(
        self, templates: "Sequence[ResourceTemplateDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceTemplateDescriptor]":
        """Transform URI template descriptors during `resources/templates/list`."""
        ...

    async def transform_resource_read(
        self,
        uri: "str",
        context: "MCPRequestContext | None",
        call_next: "ResourceReadNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Intercept a `resources/read` invocation and delegate to `call_next`."""
        ...

    async def transform_prompts(
        self, prompts: "Sequence[PromptDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[PromptDescriptor]":
        """Transform prompt descriptors during `prompts/list`."""
        ...

    async def transform_prompt_get(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None",
        call_next: "PromptGetNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Intercept a `prompts/get` invocation and delegate to `call_next`."""
        ...


class BaseTransform:
    """Pass-through base class implementing every `Transform` hook as a no-op."""

    __slots__ = ()

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Return `tools` unchanged as a new list."""
        return list(tools)

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Forward a tool call directly to `call_next`."""
        return await call_next(name, arguments, context)

    async def transform_resources(
        self, resources: "Sequence[ResourceDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceDescriptor]":
        """Return `resources` unchanged as a new list."""
        return list(resources)

    async def transform_resource_templates(
        self, templates: "Sequence[ResourceTemplateDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceTemplateDescriptor]":
        """Return `templates` unchanged as a new list."""
        return list(templates)

    async def transform_resource_read(
        self,
        uri: "str",
        context: "MCPRequestContext | None",
        call_next: "ResourceReadNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Forward a resource read directly to `call_next`."""
        return await call_next(uri, context)

    async def transform_prompts(
        self, prompts: "Sequence[PromptDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[PromptDescriptor]":
        """Return `prompts` unchanged as a new list."""
        return list(prompts)

    async def transform_prompt_get(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None",
        call_next: "PromptGetNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Forward a prompt lookup directly to `call_next`."""
        return await call_next(name, arguments, context)


class _LayerCache:
    """Request-scoped lazy memoizer of inner descriptor layers `D_0 .. D_{k-1}`."""

    __slots__ = (
        "_context",
        "_list_prompts",
        "_list_resource_templates",
        "_list_resources",
        "_list_tools",
        "_prompts",
        "_resources",
        "_templates",
        "_tools",
        "_transforms",
    )

    def __init__(
        self,
        transforms: "Sequence[Transform]",
        context: "MCPRequestContext | None",
        *,
        list_tools: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ToolDescriptor]]] | None" = None,
        list_resources: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ResourceDescriptor]]] | None" = None,
        list_resource_templates: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ResourceTemplateDescriptor]]] | None" = None,
        list_prompts: "Callable[[MCPRequestContext | None], Awaitable[Sequence[PromptDescriptor]]] | None" = None,
    ) -> "None":
        """Initialize a request-scoped layer cache."""
        self._transforms = tuple(transforms)
        self._context = context
        self._list_tools = list_tools
        self._list_resources = list_resources
        self._list_resource_templates = list_resource_templates
        self._list_prompts = list_prompts
        self._tools: dict[int, list[ToolDescriptor]] = {}
        self._resources: dict[int, list[ResourceDescriptor]] = {}
        self._templates: dict[int, list[ResourceTemplateDescriptor]] = {}
        self._prompts: dict[int, list[PromptDescriptor]] = {}

    async def get_tools(self, layer_index: "int") -> "list[ToolDescriptor]":
        """Lazily compute and memoize tool descriptors at `layer_index`."""
        if layer_index in self._tools:
            return list(self._tools[layer_index])
        if layer_index == 0:
            computed = list(await self._list_tools(self._context)) if self._list_tools is not None else []
        else:
            previous = await self.get_tools(layer_index - 1)
            computed = await self._transforms[layer_index - 1].transform_tools(previous, self._context)
        self._tools[layer_index] = computed
        return list(computed)

    async def get_resources(self, layer_index: "int") -> "list[ResourceDescriptor]":
        """Lazily compute and memoize static resource descriptors at `layer_index`."""
        if layer_index in self._resources:
            return list(self._resources[layer_index])
        if layer_index == 0:
            computed = list(await self._list_resources(self._context)) if self._list_resources is not None else []
        else:
            previous = await self.get_resources(layer_index - 1)
            computed = await self._transforms[layer_index - 1].transform_resources(previous, self._context)
        self._resources[layer_index] = computed
        return list(computed)

    async def get_resource_templates(self, layer_index: "int") -> "list[ResourceTemplateDescriptor]":
        """Lazily compute and memoize resource template descriptors at `layer_index`."""
        if layer_index in self._templates:
            return list(self._templates[layer_index])
        if layer_index == 0:
            computed = (
                list(await self._list_resource_templates(self._context))
                if self._list_resource_templates is not None
                else []
            )
        else:
            previous = await self.get_resource_templates(layer_index - 1)
            computed = await self._transforms[layer_index - 1].transform_resource_templates(previous, self._context)
        self._templates[layer_index] = computed
        return list(computed)

    async def get_prompts(self, layer_index: "int") -> "list[PromptDescriptor]":
        """Lazily compute and memoize prompt descriptors at `layer_index`."""
        if layer_index in self._prompts:
            return list(self._prompts[layer_index])
        if layer_index == 0:
            computed = list(await self._list_prompts(self._context)) if self._list_prompts is not None else []
        else:
            previous = await self.get_prompts(layer_index - 1)
            computed = await self._transforms[layer_index - 1].transform_prompts(previous, self._context)
        self._prompts[layer_index] = computed
        return list(computed)

    def build_catalog(
        self,
        layer_index: "int",
        *,
        selected_version: "str | None",
        has_selected_version: "bool",
    ) -> "PipelineCatalog":
        """Construct a fresh per-call `PipelineCatalog` bound to `layer_index`."""

        async def _list_tools() -> "list[ToolDescriptor]":
            return await self.get_tools(layer_index)

        async def _list_resources() -> "list[ResourceDescriptor]":
            return await self.get_resources(layer_index)

        async def _list_templates() -> "list[ResourceTemplateDescriptor]":
            return await self.get_resource_templates(layer_index)

        async def _list_prompts() -> "list[PromptDescriptor]":
            return await self.get_prompts(layer_index)

        return PipelineCatalog(
            list_tools=_list_tools,
            list_resources=_list_resources,
            list_resource_templates=_list_templates,
            list_prompts=_list_prompts,
            selected_version=selected_version,
            has_selected_version=has_selected_version,
        )


async def apply_tool_transforms(
    transforms: "Sequence[Transform]",
    tools: "Sequence[ToolDescriptor]",
    context: "MCPRequestContext | None",
) -> "list[ToolDescriptor]":
    """Apply `transforms` in inner-to-outer order across `tools`."""
    current = list(tools)
    for transform in transforms:
        current = await transform.transform_tools(current, context)
    return current


async def apply_resource_transforms(
    transforms: "Sequence[Transform]",
    resources: "Sequence[ResourceDescriptor]",
    context: "MCPRequestContext | None",
) -> "list[ResourceDescriptor]":
    """Apply `transforms` in inner-to-outer order across `resources`."""
    current = list(resources)
    for transform in transforms:
        current = await transform.transform_resources(current, context)
    return current


async def apply_template_transforms(
    transforms: "Sequence[Transform]",
    templates: "Sequence[ResourceTemplateDescriptor]",
    context: "MCPRequestContext | None",
) -> "list[ResourceTemplateDescriptor]":
    """Apply `transforms` in inner-to-outer order across `templates`."""
    current = list(templates)
    for transform in transforms:
        current = await transform.transform_resource_templates(current, context)
    return current


async def apply_prompt_transforms(
    transforms: "Sequence[Transform]",
    prompts: "Sequence[PromptDescriptor]",
    context: "MCPRequestContext | None",
) -> "list[PromptDescriptor]":
    """Apply `transforms` in inner-to-outer order across `prompts`."""
    current = list(prompts)
    for transform in transforms:
        current = await transform.transform_prompts(current, context)
    return current


async def run_tool_call_pipeline(
    transforms: "Sequence[Transform]",
    name: "str",
    arguments: "dict[str, Any]",
    context: "MCPRequestContext | None",
    terminal: "ToolCallTerminal",
    *,
    list_tools: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ToolDescriptor]]] | None" = None,
) -> "dict[str, Any]":
    """Execute `transforms` in outer-to-inner order for a `tools/call` invocation."""
    ordered = tuple(transforms)
    cache = _LayerCache(ordered, context, list_tools=list_tools)

    async def _invoke(
        idx: "int",
        cur_name: "str",
        cur_args: "dict[str, Any]",
        cur_ctx: "MCPRequestContext | None",
        selected_version: "str | None",
        has_selected_version: "bool",
    ) -> "dict[str, Any]":
        if idx < 0:
            return await terminal(cur_name, cur_args, cur_ctx, selected_version, has_selected_version)
        layer_catalog = cache.build_catalog(
            idx,
            selected_version=selected_version,
            has_selected_version=has_selected_version,
        )

        async def _call_next(
            next_name: "str",
            next_args: "dict[str, Any]",
            next_ctx: "MCPRequestContext | None",
        ) -> "dict[str, Any]":
            return await _invoke(
                idx - 1,
                next_name,
                next_args,
                next_ctx,
                layer_catalog.selected_version,
                layer_catalog.has_selected_version,
            )

        return await ordered[idx].transform_tool_call(
            cur_name,
            cur_args,
            cur_ctx,
            _call_next,
            catalog=layer_catalog,
        )

    return await _invoke(len(ordered) - 1, name, dict(arguments), context, None, False)


async def run_resource_read_pipeline(
    transforms: "Sequence[Transform]",
    uri: "str",
    context: "MCPRequestContext | None",
    terminal: "ResourceReadTerminal",
    *,
    list_resources: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ResourceDescriptor]]] | None" = None,
    list_resource_templates: "Callable[[MCPRequestContext | None], Awaitable[Sequence[ResourceTemplateDescriptor]]] | None" = None,
) -> "dict[str, Any]":
    """Execute `transforms` in outer-to-inner order for a `resources/read` invocation."""
    ordered = tuple(transforms)
    cache = _LayerCache(
        ordered,
        context,
        list_resources=list_resources,
        list_resource_templates=list_resource_templates,
    )

    async def _invoke(
        idx: "int",
        cur_uri: "str",
        cur_ctx: "MCPRequestContext | None",
        selected_version: "str | None",
        has_selected_version: "bool",
    ) -> "dict[str, Any]":
        if idx < 0:
            return await terminal(cur_uri, cur_ctx, selected_version, has_selected_version)
        layer_catalog = cache.build_catalog(
            idx,
            selected_version=selected_version,
            has_selected_version=has_selected_version,
        )

        async def _call_next(
            next_uri: "str",
            next_ctx: "MCPRequestContext | None",
        ) -> "dict[str, Any]":
            return await _invoke(
                idx - 1,
                next_uri,
                next_ctx,
                layer_catalog.selected_version,
                layer_catalog.has_selected_version,
            )

        return await ordered[idx].transform_resource_read(
            cur_uri,
            cur_ctx,
            _call_next,
            catalog=layer_catalog,
        )

    return await _invoke(len(ordered) - 1, uri, context, None, False)


async def run_prompt_get_pipeline(
    transforms: "Sequence[Transform]",
    name: "str",
    arguments: "dict[str, str]",
    context: "MCPRequestContext | None",
    terminal: "PromptGetTerminal",
    *,
    list_prompts: "Callable[[MCPRequestContext | None], Awaitable[Sequence[PromptDescriptor]]] | None" = None,
) -> "dict[str, Any]":
    """Execute `transforms` in outer-to-inner order for a `prompts/get` invocation."""
    ordered = tuple(transforms)
    cache = _LayerCache(ordered, context, list_prompts=list_prompts)

    async def _invoke(
        idx: "int",
        cur_name: "str",
        cur_args: "dict[str, str]",
        cur_ctx: "MCPRequestContext | None",
        selected_version: "str | None",
        has_selected_version: "bool",
    ) -> "dict[str, Any]":
        if idx < 0:
            return await terminal(cur_name, cur_args, cur_ctx, selected_version, has_selected_version)
        layer_catalog = cache.build_catalog(
            idx,
            selected_version=selected_version,
            has_selected_version=has_selected_version,
        )

        async def _call_next(
            next_name: "str",
            next_args: "dict[str, str]",
            next_ctx: "MCPRequestContext | None",
        ) -> "dict[str, Any]":
            return await _invoke(
                idx - 1,
                next_name,
                next_args,
                next_ctx,
                layer_catalog.selected_version,
                layer_catalog.has_selected_version,
            )

        return await ordered[idx].transform_prompt_get(
            cur_name,
            cur_args,
            cur_ctx,
            _call_next,
            catalog=layer_catalog,
        )

    return await _invoke(len(ordered) - 1, name, dict(arguments), context, None, False)


class Namespace(BaseTransform):
    """Reversible transform prefixing tool/prompt names and resource URIs or templates."""

    __slots__ = ("_name_prefix", "_prefix", "_resource_mode", "_separator")

    def __init__(
        self,
        prefix: "str",
        *,
        separator: "str" = "_",
        resource_mode: "Literal['path', 'scheme']" = "path",
    ) -> "None":
        """Initialize a `Namespace` transform with validated prefix, separator, and URI mode."""
        if not isinstance(prefix, str) or _NAMESPACE_PREFIX_RE.match(prefix) is None:
            msg = f"Invalid namespace prefix {prefix!r}: must match ^[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}$"
            raise ValueError(msg)
        if not isinstance(separator, str) or not separator or any(ch.isspace() for ch in separator):
            msg = f"Invalid namespace separator {separator!r}: must be non-empty without whitespace"
            raise ValueError(msg)
        if resource_mode not in ("path", "scheme"):
            msg = f"Invalid resource_mode {resource_mode!r}: expected 'path' or 'scheme'"  # type: ignore[unreachable]
            raise ValueError(msg)
        self._prefix = prefix
        self._separator = separator
        self._resource_mode: Literal["path", "scheme"] = resource_mode
        self._name_prefix = f"{prefix}{separator}"

    @property
    def prefix(self) -> "str":
        """Validated namespace prefix string."""
        return self._prefix

    @property
    def separator(self) -> "str":
        """Separator placed between `prefix` and tool or prompt names."""
        return self._separator

    @property
    def resource_mode(self) -> "Literal['path', 'scheme']":
        """Resource URI namespacing strategy (`'path'` or `'scheme'`)."""
        return self._resource_mode

    def _prefix_uri(self, uri: "str") -> "str":
        """Apply this namespace to a resource URI or URI template."""
        if "://" in uri:
            scheme, rest = uri.split("://", 1)
            if self._resource_mode == "path":
                return f"{scheme}://{self._prefix}/{rest}"
            return f"{self._prefix}+{scheme}://{rest}"
        if self._resource_mode == "path":
            return f"{self._name_prefix}{uri}"
        return f"{self._prefix}+{uri}"

    def _unwrap_uri(self, uri: "str") -> "str | None":
        """Remove this namespace from a concrete resource URI, or return `None` on mismatch."""
        result: str | None = None
        if "://" in uri:
            scheme, rest = uri.split("://", 1)
            if self._resource_mode == "path":
                path_prefix = f"{self._prefix}/"
                if rest.startswith(path_prefix):
                    result = f"{scheme}://{rest[len(path_prefix) :]}"
            else:
                scheme_prefix = f"{self._prefix}+"
                if scheme.startswith(scheme_prefix) and len(scheme) > len(scheme_prefix):
                    result = f"{scheme[len(scheme_prefix) :]}://{rest}"
        else:
            prefix = self._name_prefix if self._resource_mode == "path" else f"{self._prefix}+"
            if uri.startswith(prefix) and len(uri) > len(prefix):
                result = uri[len(prefix) :]
        return result

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Prefix each tool descriptor's name while preserving `original_name`."""
        return [
            msgspec.structs.replace(
                desc,
                name=f"{self._name_prefix}{desc.name}",
                original_name=desc.original_name if desc.original_name is not None else desc.name,
            )
            for desc in tools
        ]

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Strip this namespace prefix from `name` or fail closed with `INVALID_PARAMS`."""
        if not name.startswith(self._name_prefix) or len(name) == len(self._name_prefix):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        inner_name = name[len(self._name_prefix) :]
        return await call_next(inner_name, arguments, context)

    async def transform_resources(
        self, resources: "Sequence[ResourceDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceDescriptor]":
        """Namespace each static resource URI while preserving `original_uri`."""
        return [
            msgspec.structs.replace(
                desc,
                uri=self._prefix_uri(desc.uri),
                original_uri=desc.original_uri if desc.original_uri is not None else desc.uri,
            )
            for desc in resources
        ]

    async def transform_resource_templates(
        self, templates: "Sequence[ResourceTemplateDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceTemplateDescriptor]":
        """Namespace each resource URI template while preserving `original_template`."""
        return [
            msgspec.structs.replace(
                desc,
                uri_template=self._prefix_uri(desc.uri_template),
                original_template=desc.original_template if desc.original_template is not None else desc.uri_template,
            )
            for desc in templates
        ]

    async def transform_resource_read(
        self,
        uri: "str",
        context: "MCPRequestContext | None",
        call_next: "ResourceReadNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Unwrap this namespace from `uri` or fail closed with `INVALID_PARAMS`."""
        inner_uri = self._unwrap_uri(uri)
        if inner_uri is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
        return await call_next(inner_uri, context)

    async def transform_prompts(
        self, prompts: "Sequence[PromptDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[PromptDescriptor]":
        """Prefix each prompt descriptor's name while preserving `original_name`."""
        return [
            msgspec.structs.replace(
                desc,
                name=f"{self._name_prefix}{desc.name}",
                original_name=desc.original_name if desc.original_name is not None else desc.name,
            )
            for desc in prompts
        ]

    async def transform_prompt_get(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None",
        call_next: "PromptGetNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Strip this namespace prefix from `name` or fail closed with `INVALID_PARAMS`."""
        if not name.startswith(self._name_prefix) or len(name) == len(self._name_prefix):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))
        inner_name = name[len(self._name_prefix) :]
        return await call_next(inner_name, arguments, context)


def _validate_tool_transform_mappings(
    arg_renames: "Mapping[str, str] | None",
    hidden_args: "Mapping[str, Any] | None",
    arg_descriptions: "Mapping[str, str] | None",
) -> "tuple[dict[str, str], dict[str, Any], dict[str, str]]":
    """Validate and copy `ToolTransform` argument rename, hidden, and description mappings."""
    renames: dict[str, str] = {}
    if arg_renames is not None:
        for old_key, new_key in arg_renames.items():
            if not isinstance(old_key, str) or not old_key:
                msg = f"arg_renames source key must be a non-empty string, got {old_key!r}"
                raise ValueError(msg)
            if not isinstance(new_key, str) or not new_key:
                msg = f"arg_renames target value must be a non-empty string, got {new_key!r}"
                raise ValueError(msg)
            renames[old_key] = new_key
    if len(set(renames.values())) != len(renames):
        msg = "arg_renames target values must be unique"
        raise ValueError(msg)

    hidden: dict[str, Any] = {}
    if hidden_args is not None:
        for hidden_key, hidden_value in hidden_args.items():
            if not isinstance(hidden_key, str) or not hidden_key:
                msg = f"hidden_args key must be a non-empty string, got {hidden_key!r}"
                raise ValueError(msg)
            hidden[hidden_key] = copy.deepcopy(hidden_value)

    conflicting_keys = (set(renames.keys()) | set(renames.values())) & set(hidden.keys())
    if conflicting_keys:
        msg = f"arg_renames and hidden_args cannot share keys: {sorted(conflicting_keys)}"
        raise ValueError(msg)

    descriptions: dict[str, str] = {}
    if arg_descriptions is not None:
        for desc_key, raw_desc_val in arg_descriptions.items():
            if not isinstance(desc_key, str) or not desc_key:
                msg = f"arg_descriptions key must be a non-empty string, got {desc_key!r}"
                raise ValueError(msg)
            desc_val: Any = raw_desc_val
            if not isinstance(desc_val, str):
                msg = f"arg_descriptions value must be a string, got {type(desc_val).__name__}"
                raise TypeError(msg)
            descriptions[desc_key] = desc_val

    return renames, hidden, descriptions


class ToolTransform(BaseTransform):
    """Reversible transform renaming one tool, reshaping its input schema, and injecting hidden args."""

    __slots__ = (
        "_arg_descriptions",
        "_arg_renames",
        "_description",
        "_external_name",
        "_extra_meta",
        "_hidden_args",
        "_name",
        "_reverse_arg_renames",
        "_stale_arg_names",
        "_target",
        "_title",
    )

    def __init__(
        self,
        target: "str",
        *,
        name: "str | None" = None,
        description: "str | None" = None,
        title: "str | None" = None,
        arg_renames: "Mapping[str, str] | None" = None,
        arg_descriptions: "Mapping[str, str] | None" = None,
        hidden_args: "Mapping[str, Any] | None" = None,
        extra_meta: "Mapping[str, Any] | None" = None,
    ) -> "None":
        """Initialize `ToolTransform` validating target, renames, and non-overlapping hidden arguments."""
        if not isinstance(target, str) or not target.strip():
            msg = f"ToolTransform target must be a non-empty string, got {target!r}"
            raise ValueError(msg)
        if name is not None and (not isinstance(name, str) or not name.strip()):
            msg = f"ToolTransform name must be a non-empty string, got {name!r}"
            raise ValueError(msg)

        renames, hidden, descriptions = _validate_tool_transform_mappings(arg_renames, hidden_args, arg_descriptions)
        self._target = target
        self._name = name
        self._external_name = name if name is not None else target
        self._description = description
        self._title = title
        self._arg_renames = renames
        self._reverse_arg_renames = {new_key: old_key for old_key, new_key in renames.items()}
        new_name_set = set(renames.values())
        self._stale_arg_names = frozenset(old_key for old_key in renames if old_key not in new_name_set)
        self._arg_descriptions = descriptions
        self._hidden_args = hidden
        self._extra_meta = copy.deepcopy(dict(extra_meta)) if extra_meta is not None else None

    @property
    def target(self) -> "str":
        """Inner tool name targeted by this transform."""
        return self._target

    @property
    def name(self) -> "str | None":
        """Optional replacement external tool name."""
        return self._name

    @property
    def external_name(self) -> "str":
        """Effective external tool name (`name` if provided, otherwise `target`)."""
        return self._external_name

    def _reshape_schema(self, input_schema: "Mapping[str, Any]") -> "dict[str, Any]":
        """Deep-copy and reshape `input_schema` for argument renames, hidden args, and descriptions."""
        schema: dict[str, Any] = copy.deepcopy(dict(input_schema))
        raw_props = schema.get("properties")
        if isinstance(raw_props, dict):
            new_props: dict[str, Any] = {}
            for raw_prop_name, prop_schema in raw_props.items():
                if not isinstance(raw_prop_name, str):
                    continue
                if raw_prop_name in self._hidden_args:
                    continue
                out_name = self._arg_renames.get(raw_prop_name, raw_prop_name)
                prop_copy = copy.deepcopy(prop_schema)
                override_desc = self._arg_descriptions.get(out_name)
                if override_desc is None:
                    override_desc = self._arg_descriptions.get(raw_prop_name)
                if override_desc is not None and isinstance(prop_copy, dict):
                    prop_copy["description"] = override_desc
                new_props[out_name] = prop_copy
            schema["properties"] = new_props

        raw_required = schema.get("required")
        if isinstance(raw_required, list):
            new_required: list[Any] = []
            for req_name in raw_required:
                if isinstance(req_name, str):
                    if req_name in self._hidden_args:
                        continue
                    mapped_req = self._arg_renames.get(req_name, req_name)
                    if mapped_req not in new_required:
                        new_required.append(mapped_req)
                else:
                    new_required.append(req_name)
            if new_required:
                schema["required"] = new_required
            else:
                schema.pop("required", None)

        return schema

    def _merge_meta(self, meta: "dict[str, Any] | None") -> "dict[str, Any] | None":
        """Deep-merge `extra_meta` onto `meta` without mutating either input."""
        if self._extra_meta is None:
            return meta
        if meta is None:
            return copy.deepcopy(self._extra_meta)
        return _deep_merge_dicts(meta, self._extra_meta)

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Reshape every tool descriptor matching `target`, preserving tags, version, and provenance."""
        transformed: list[ToolDescriptor] = []
        for desc in tools:
            if desc.name != self._target:
                transformed.append(desc)
                continue
            original_name = (
                desc.original_name
                if desc.original_name is not None
                else (desc.name if self._name is not None else None)
            )
            transformed.append(
                msgspec.structs.replace(
                    desc,
                    name=self._external_name,
                    description=self._description if self._description is not None else desc.description,
                    title=self._title if self._title is not None else desc.title,
                    input_schema=self._reshape_schema(desc.input_schema),
                    meta=self._merge_meta(desc.meta),
                    original_name=original_name,
                )
            )
        return transformed

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Validate renamed/hidden arguments, inject hidden defaults, and route calls to `target`."""
        if self._name is not None and self._name != self._target and name == self._target:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        if name != self._external_name:
            return await call_next(name, arguments, context)

        for key in arguments:
            if key in self._hidden_args:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Argument {key!r} is hidden and cannot be supplied by the caller",
                    )
                )
            if key in self._stale_arg_names:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"Unknown renamed argument {key!r} for tool {self._external_name!r}",
                    )
                )

        mapped_args: dict[str, Any] = {
            self._reverse_arg_renames.get(key, key): value for key, value in arguments.items()
        }
        for hidden_key, hidden_value in self._hidden_args.items():
            mapped_args[hidden_key] = copy.deepcopy(hidden_value)
        return await call_next(self._target, mapped_args, context)


VisibilityPredicate = Callable[[PrimitiveKind, Any, "MCPRequestContext | None"], Awaitable[bool] | bool]


class Visibility(BaseTransform):
    """Fail-closed visibility filter enforced identically across list and direct invocation paths."""

    __slots__ = ("_include_prompts", "_include_resources", "_include_tools", "_predicate")

    def __init__(
        self,
        predicate: "VisibilityPredicate",
        *,
        include_tools: "bool" = True,
        include_resources: "bool" = True,
        include_prompts: "bool" = True,
    ) -> "None":
        """Initialize `Visibility` with a sync or async fail-closed predicate."""
        raw_predicate: Any = predicate
        if not callable(raw_predicate):
            msg = f"Visibility predicate must be callable, got {type(raw_predicate).__name__}"
            raise TypeError(msg)
        self._predicate = predicate
        self._include_tools = include_tools
        self._include_resources = include_resources
        self._include_prompts = include_prompts

    @classmethod
    def allow(
        cls,
        *,
        names: "Collection[str] | None" = None,
        tags: "Collection[str] | None" = None,
        include_tools: "bool" = True,
        include_resources: "bool" = True,
        include_prompts: "bool" = True,
    ) -> "Visibility":
        """Create an allowlist `Visibility` matching any identifier in `names` or any tag in `tags`."""
        if names is None and tags is None:
            msg = "Visibility.allow requires at least one of 'names' or 'tags'"
            raise ValueError(msg)
        allowed_names = _validate_string_collection(names, "names") or frozenset()
        allowed_tags = _validate_string_collection(tags, "tags") or frozenset()

        def _predicate(_kind: "PrimitiveKind", descriptor: "Any", _context: "MCPRequestContext | None") -> "bool":
            if allowed_names and any(ident in allowed_names for ident in _descriptor_names(descriptor)):
                return True
            if allowed_tags:
                desc_tags = getattr(descriptor, "tags", ())
                if any(tag in allowed_tags for tag in desc_tags):
                    return True
            return False

        return cls(
            _predicate,
            include_tools=include_tools,
            include_resources=include_resources,
            include_prompts=include_prompts,
        )

    @classmethod
    def deny(
        cls,
        *,
        names: "Collection[str] | None" = None,
        tags: "Collection[str] | None" = None,
        include_tools: "bool" = True,
        include_resources: "bool" = True,
        include_prompts: "bool" = True,
    ) -> "Visibility":
        """Create a denylist `Visibility` blocking any identifier in `names` or any tag in `tags`."""
        if names is None and tags is None:
            msg = "Visibility.deny requires at least one of 'names' or 'tags'"
            raise ValueError(msg)
        denied_names = _validate_string_collection(names, "names") or frozenset()
        denied_tags = _validate_string_collection(tags, "tags") or frozenset()

        def _predicate(_kind: "PrimitiveKind", descriptor: "Any", _context: "MCPRequestContext | None") -> "bool":
            if denied_names and any(ident in denied_names for ident in _descriptor_names(descriptor)):
                return False
            if denied_tags:
                desc_tags = getattr(descriptor, "tags", ())
                if any(tag in denied_tags for tag in desc_tags):
                    return False
            return True

        return cls(
            _predicate,
            include_tools=include_tools,
            include_resources=include_resources,
            include_prompts=include_prompts,
        )

    async def _evaluate(
        self,
        kind: "PrimitiveKind",
        descriptor: "Any",
        context: "MCPRequestContext | None",
    ) -> "bool":
        """Evaluate the visibility predicate fail-closed, logging a warning and returning `False` on error."""
        try:
            outcome = self._predicate(kind, descriptor, context)
            return bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
        except Exception:
            _logger.warning(
                "Visibility predicate failed for %s %r; denying access",
                kind,
                _descriptor_identifier(kind, descriptor),
                exc_info=True,
            )
            return False

    async def _filter_allowed_candidates(
        self,
        candidates: "Sequence[tuple[PrimitiveKind, _TDesc]]",
        context: "MCPRequestContext | None",
        catalog: "PipelineCatalog",
    ) -> "bool":
        """Evaluate every candidate descriptor, selecting the best allowed version if only a subset passes."""
        if not candidates:
            return False
        allowed: list[_TDesc] = []
        for candidate_kind, candidate_desc in candidates:
            if await self._evaluate(candidate_kind, candidate_desc, context):
                allowed.append(candidate_desc)
        if not allowed:
            return False
        if len(allowed) < len(candidates) and not catalog.has_selected_version:
            catalog.select_version(_pick_highest_candidate(allowed).version)
        return True

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Filter tool descriptors through the visibility predicate when `include_tools` is enabled."""
        if not self._include_tools:
            return list(tools)
        return [desc for desc in tools if await self._evaluate("tool", desc, context)]

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Enforce visibility fail-closed before delegating a `tools/call` invocation."""
        if not self._include_tools:
            return await call_next(name, arguments, context)

        if catalog is None:
            stub = ToolDescriptor(name=name)
            if not await self._evaluate("tool", stub, context):
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
            return await call_next(name, arguments, context)

        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=False)
        tools = await catalog.list_tools()
        matching = [desc for desc in tools if desc.name == name]
        if has_requested:
            matching = [desc for desc in matching if desc.version == requested]
        candidates: list[tuple[PrimitiveKind, ToolDescriptor]] = [("tool", desc) for desc in matching]
        if not await self._filter_allowed_candidates(candidates, context, catalog):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        return await call_next(name, arguments, context)

    async def transform_resources(
        self, resources: "Sequence[ResourceDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceDescriptor]":
        """Filter static resource descriptors through the visibility predicate when `include_resources` is enabled."""
        if not self._include_resources:
            return list(resources)
        return [desc for desc in resources if await self._evaluate("resource", desc, context)]

    async def transform_resource_templates(
        self, templates: "Sequence[ResourceTemplateDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceTemplateDescriptor]":
        """Filter resource template descriptors through the visibility predicate when `include_resources` is enabled."""
        if not self._include_resources:
            return list(templates)
        return [desc for desc in templates if await self._evaluate("resource_template", desc, context)]

    async def transform_resource_read(
        self,
        uri: "str",
        context: "MCPRequestContext | None",
        call_next: "ResourceReadNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Enforce visibility fail-closed before delegating a `resources/read` invocation."""
        if not self._include_resources:
            return await call_next(uri, context)

        if catalog is None:
            stub = ResourceDescriptor(uri=uri, name=uri)
            if not await self._evaluate("resource", stub, context):
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
            return await call_next(uri, context)

        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=False)
        resources = await catalog.list_resources()
        static_matches = [desc for desc in resources if desc.uri == uri]
        if has_requested:
            static_matches = [desc for desc in static_matches if desc.version == requested]
        if static_matches:
            static_candidates: list[tuple[PrimitiveKind, ResourceDescriptor]] = [
                ("resource", desc) for desc in static_matches
            ]
            if not await self._filter_allowed_candidates(static_candidates, context, catalog):
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
            return await call_next(uri, context)

        templates = await catalog.list_resource_templates()
        template_matches = [desc for desc in templates if _safe_match_uri(desc.uri_template, uri)]
        if has_requested:
            template_matches = [desc for desc in template_matches if desc.version == requested]
        template_candidates: list[tuple[PrimitiveKind, ResourceTemplateDescriptor]] = [
            ("resource_template", desc) for desc in template_matches
        ]
        if not await self._filter_allowed_candidates(template_candidates, context, catalog):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
        return await call_next(uri, context)

    async def transform_prompts(
        self, prompts: "Sequence[PromptDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[PromptDescriptor]":
        """Filter prompt descriptors through the visibility predicate when `include_prompts` is enabled."""
        if not self._include_prompts:
            return list(prompts)
        return [desc for desc in prompts if await self._evaluate("prompt", desc, context)]

    async def transform_prompt_get(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None",
        call_next: "PromptGetNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Enforce visibility fail-closed before delegating a `prompts/get` invocation."""
        if not self._include_prompts:
            return await call_next(name, arguments, context)

        if catalog is None:
            stub = PromptDescriptor(name=name)
            if not await self._evaluate("prompt", stub, context):
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))
            return await call_next(name, arguments, context)

        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=False)
        prompts = await catalog.list_prompts()
        matching = [desc for desc in prompts if desc.name == name]
        if has_requested:
            matching = [desc for desc in matching if desc.version == requested]
        candidates: list[tuple[PrimitiveKind, PromptDescriptor]] = [("prompt", desc) for desc in matching]
        if not await self._filter_allowed_candidates(candidates, context, catalog):
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))
        return await call_next(name, arguments, context)


class VersionFilter(BaseTransform):
    """SemVer range filter and deduplicator enforced across list and invocation phases."""

    __slots__ = (
        "_deduplicate",
        "_exclude_keys",
        "_include_keys",
        "_include_unversioned",
        "_max_key",
        "_max_version",
        "_min_key",
        "_min_version",
    )

    def __init__(
        self,
        *,
        min_version: "str | None" = None,
        max_version: "str | None" = None,
        include_versions: "Collection[str] | None" = None,
        exclude_versions: "Collection[str] | None" = None,
        include_unversioned: "bool" = True,
        deduplicate: "Literal['highest', 'all']" = "highest",
    ) -> "None":
        """Initialize `VersionFilter` validating SemVer bounds and deduplication mode."""
        min_key = parse_version_key(min_version) if min_version is not None else None
        max_key = parse_version_key(max_version) if max_version is not None else None
        if min_key is not None and max_key is not None and min_key > max_key:
            msg = f"min_version ({min_version!r}) cannot exceed max_version ({max_version!r})"
            raise ValueError(msg)

        raw_include = _validate_string_collection(include_versions, "include_versions")
        raw_exclude = _validate_string_collection(exclude_versions, "exclude_versions")
        include_keys = frozenset(parse_version_key(v) for v in raw_include) if raw_include is not None else None
        exclude_keys = frozenset(parse_version_key(v) for v in raw_exclude) if raw_exclude is not None else frozenset()

        if deduplicate not in ("highest", "all"):
            msg = f"Invalid deduplicate mode {deduplicate!r}: expected 'highest' or 'all'"  # type: ignore[unreachable]
            raise ValueError(msg)

        self._min_version = min_version
        self._max_version = max_version
        self._min_key = min_key
        self._max_key = max_key
        self._include_keys = include_keys
        self._exclude_keys = exclude_keys
        self._include_unversioned = include_unversioned
        self._deduplicate: Literal["highest", "all"] = deduplicate

    @property
    def min_version(self) -> "str | None":
        """Inclusive lower SemVer bound, if configured."""
        return self._min_version

    @property
    def max_version(self) -> "str | None":
        """Inclusive upper SemVer bound, if configured."""
        return self._max_version

    @property
    def include_unversioned(self) -> "bool":
        """Whether descriptors with `version=None` survive filtering."""
        return self._include_unversioned

    @property
    def deduplicate(self) -> "Literal['highest', 'all']":
        """Version deduplication policy (`'highest'` or `'all'`)."""
        return self._deduplicate

    def _matches_version(self, version: "str | None") -> "bool":
        """Return `True` when `version` satisfies configured bounds and include/exclude sets."""
        if version is None:
            return self._include_unversioned
        try:
            key = parse_version_key(version)
        except (TypeError, ValueError):
            return False
        if self._min_key is not None and key < self._min_key:
            return False
        if self._max_key is not None and key > self._max_key:
            return False
        if self._include_keys is not None and key not in self._include_keys:
            return False
        return key not in self._exclude_keys

    def _filter_descriptors(
        self,
        descriptors: "Sequence[_TDesc]",
        key_fn: "Callable[[_TDesc], str]",
    ) -> "list[_TDesc]":
        """Filter descriptors by version bounds and optionally collapse to highest per key."""
        surviving = [desc for desc in descriptors if self._matches_version(desc.version)]
        if self._deduplicate == "all":
            return surviving
        winners: dict[str, tuple[tuple[int, VersionKey, str], _TDesc]] = {}
        for desc in surviving:
            key = key_fn(desc)
            rank = _version_rank(desc.version)
            existing = winners.get(key)
            if existing is None or rank > existing[0]:
                winners[key] = (rank, desc)
        return [pair[1] for pair in winners.values()]

    def _select_candidate_version(
        self,
        candidates: "Sequence[_TDesc]",
        *,
        kind_label: "str",
        identifier: "str",
        requested: "str | None",
        has_requested: "bool",
    ) -> "str | None":
        """Resolve and validate the winning version from surviving candidates or raise `INVALID_PARAMS`."""
        if not candidates:
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message=f"{kind_label} not found: {identifier}")
            )
        if self._deduplicate == "highest":
            winner = _pick_highest_candidate(candidates)
            if has_requested and requested != winner.version:
                raise JSONRPCErrorException(
                    JSONRPCError(
                        code=INVALID_PARAMS,
                        message=f"{kind_label} {identifier!r} version {requested!r} is not available",
                    )
                )
            return winner.version

        if has_requested:
            for candidate in candidates:
                if candidate.version == requested:
                    return candidate.version
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INVALID_PARAMS,
                    message=f"{kind_label} {identifier!r} version {requested!r} is not available",
                )
            )
        return _pick_highest_candidate(candidates).version

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Filter and optionally deduplicate tool descriptors by SemVer bounds."""
        return self._filter_descriptors(tools, lambda desc: desc.name)

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Select and enforce a valid tool version before delegating to `call_next`."""
        if catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=True)
        tools = await catalog.list_tools()
        surviving = [desc for desc in tools if desc.name == name and self._matches_version(desc.version)]
        chosen = self._select_candidate_version(
            surviving,
            kind_label="Tool",
            identifier=name,
            requested=requested,
            has_requested=has_requested,
        )
        catalog.select_version(chosen)
        return await call_next(name, arguments, context)

    async def transform_resources(
        self, resources: "Sequence[ResourceDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceDescriptor]":
        """Filter and optionally deduplicate static resource descriptors by SemVer bounds."""
        return self._filter_descriptors(resources, lambda desc: desc.uri)

    async def transform_resource_templates(
        self, templates: "Sequence[ResourceTemplateDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ResourceTemplateDescriptor]":
        """Filter and optionally deduplicate resource template descriptors by SemVer bounds."""
        return self._filter_descriptors(templates, lambda desc: desc.uri_template)

    async def transform_resource_read(
        self,
        uri: "str",
        context: "MCPRequestContext | None",
        call_next: "ResourceReadNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Select and enforce a valid resource or template version before delegating to `call_next`."""
        if catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=True)
        resources = await catalog.list_resources()
        surviving_static = [desc for desc in resources if desc.uri == uri and self._matches_version(desc.version)]

        if surviving_static:
            if (
                self._deduplicate == "all"
                and has_requested
                and not any(desc.version == requested for desc in surviving_static)
            ):
                templates = await catalog.list_resource_templates()
                surviving_templates = [
                    desc
                    for desc in templates
                    if _safe_match_uri(desc.uri_template, uri) and self._matches_version(desc.version)
                ]
                if surviving_templates:
                    chosen = self._select_candidate_version(
                        surviving_templates,
                        kind_label="Resource",
                        identifier=uri,
                        requested=requested,
                        has_requested=has_requested,
                    )
                else:
                    chosen = self._select_candidate_version(
                        surviving_static,
                        kind_label="Resource",
                        identifier=uri,
                        requested=requested,
                        has_requested=has_requested,
                    )
            else:
                chosen = self._select_candidate_version(
                    surviving_static,
                    kind_label="Resource",
                    identifier=uri,
                    requested=requested,
                    has_requested=has_requested,
                )
        else:
            templates = await catalog.list_resource_templates()
            surviving_templates = [
                desc
                for desc in templates
                if _safe_match_uri(desc.uri_template, uri) and self._matches_version(desc.version)
            ]
            chosen = self._select_candidate_version(
                surviving_templates,
                kind_label="Resource",
                identifier=uri,
                requested=requested,
                has_requested=has_requested,
            )

        catalog.select_version(chosen)
        return await call_next(uri, context)

    async def transform_prompts(
        self, prompts: "Sequence[PromptDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[PromptDescriptor]":
        """Filter and optionally deduplicate prompt descriptors by SemVer bounds."""
        return self._filter_descriptors(prompts, lambda desc: desc.name)

    async def transform_prompt_get(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None",
        call_next: "PromptGetNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Select and enforce a valid prompt version before delegating to `call_next`."""
        if catalog is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))
        requested, has_requested = _extract_requested_version(context, catalog, validate_semver=True)
        prompts = await catalog.list_prompts()
        surviving = [desc for desc in prompts if desc.name == name and self._matches_version(desc.version)]
        chosen = self._select_candidate_version(
            surviving,
            kind_label="Prompt",
            identifier=name,
            requested=requested,
            has_requested=has_requested,
        )
        catalog.select_version(chosen)
        return await call_next(name, arguments, context)


def __getattr__(name: "str") -> "Any":
    """Lazily forward `CodeMode`, `CodeModeConfig`, and `CodeModeError` from `litestar_mcp.mcp.codemode`."""
    if name in _LAZY_CODEMODE_EXPORTS:
        module = importlib.import_module("litestar_mcp.mcp.codemode")
        return getattr(module, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> "list[str]":
    """Return module attributes including lazily forwarded `CodeMode` exports."""
    return sorted({*globals(), *__all__, *_LAZY_CODEMODE_EXPORTS})

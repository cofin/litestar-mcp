"""Layered MCP primitive descriptors and provider implementations."""

import contextlib
import copy
import importlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import is_dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

import anyio
import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCError, JSONRPCErrorException

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager

    from litestar_mcp.mcp.app import MCP
    from litestar_mcp.mcp.plugin import LitestarMCP
    from litestar_mcp.mcp.service import MCPHandlerService, MCPRequestContext

__all__ = (
    "VERSION_META_KEY",
    "LocalProvider",
    "MountedServerProvider",
    "PromptDescriptor",
    "Provider",
    "ProxyProvider",
    "RemoteMCPClient",
    "ResourceDescriptor",
    "ResourceTemplateDescriptor",
    "ScopedProvider",
    "ToolDescriptor",
)

_logger = logging.getLogger(__name__)
_MAX_PAGINATION_PAGES = 1000

VERSION_META_KEY: str = "litestar_mcp/version"
"""MCP `_meta` key carrying primitive version strings on wire descriptors."""


def _build_wire_meta(meta: "dict[str, Any] | None", version: "str | None") -> "dict[str, Any] | None":
    """Return a deep-copied wire `_meta` dict injecting `VERSION_META_KEY` when `version` is set."""
    if meta is None and version is None:
        return None
    merged: dict[str, Any] = copy.deepcopy(dict(meta)) if meta is not None else {}
    if version is not None:
        merged[VERSION_META_KEY] = version
    return merged


def _extract_meta_and_version(raw_meta: "Any") -> "tuple[dict[str, Any] | None, str | None]":
    """Deep-copy an incoming wire `_meta` mapping and extract string `VERSION_META_KEY` if present."""
    if not isinstance(raw_meta, Mapping):
        return None, None
    meta_copy: dict[str, Any] = copy.deepcopy(dict(raw_meta))
    raw_version = meta_copy.get(VERSION_META_KEY)
    version = raw_version if isinstance(raw_version, str) and raw_version.strip() else None
    return meta_copy, version


def _freeze_meta(value: "Any") -> "Any":
    """Recursively freeze nested mappings and sequences into `MappingProxyType` and `tuple`."""
    if not isinstance(value, (Mapping, list, tuple)):
        return value
    root: dict[str, Any] = {"v": value}
    stack: list[tuple[Any, Any, Any, bool]] = [(root, "v", value, False)]
    while stack:
        parent, key, current, visited = stack.pop()
        if isinstance(current, Mapping):
            if visited:
                parent[key] = MappingProxyType(current)
            else:
                copied_dict: dict[Any, Any] = {}
                stack.append((parent, key, copied_dict, True))
                for child_key, item in current.items():
                    if isinstance(item, (Mapping, list, tuple)):
                        stack.append((copied_dict, child_key, item, False))
                    else:
                        copied_dict[child_key] = item
        elif isinstance(current, (list, tuple)):
            if visited:
                parent[key] = tuple(current)
            else:
                copied_list = list(current)
                stack.append((parent, key, copied_list, True))
                for idx, item in enumerate(copied_list):
                    if isinstance(item, (Mapping, list, tuple)):
                        stack.append((copied_list, idx, item, False))
    return root["v"]


def _unfreeze_meta(value: "Any") -> "Any":
    """Recursively convert frozen mappings and tuples into plain deep-copied dicts and lists."""
    if isinstance(value, Mapping):
        return {k: _unfreeze_meta(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_meta(item) for item in value]
    return copy.deepcopy(value)


class ToolDescriptor(msgspec.Struct, frozen=True, kw_only=True):
    """Immutable descriptor representing one advertised MCP tool."""

    name: str
    """Logical MCP tool name."""
    description: str = ""
    """LLM-facing description string."""
    input_schema: dict[str, Any] = msgspec.field(default_factory=lambda: {"type": "object", "properties": {}})
    """JSON Schema 2020-12 input parameter definition."""
    output_schema: dict[str, Any] | None = None
    """Optional JSON Schema 2020-12 root object output definition."""
    annotations: dict[str, Any] | None = None
    """Optional MCP `ToolAnnotations` hints."""
    title: str | None = None
    """Optional human-readable display title."""
    icons: list[dict[str, Any]] | None = None
    """Optional icon descriptor objects."""
    meta: dict[str, Any] | None = None
    """Optional MCP `_meta` mapping."""
    version: str | None = None
    """Optional primitive version identifier."""
    tags: tuple[str, ...] = ()
    """Immutable tag tuple used by visibility and filtering transforms."""
    source_provider: str | None = None
    """Name of the originating provider."""
    original_name: str | None = None
    """Original upstream tool name prior to renaming transforms."""

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Render this descriptor as a deep-copied MCP `tools/list` wire dict."""
        entry: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": copy.deepcopy(self.input_schema),
        }
        if self.output_schema is not None:
            entry["outputSchema"] = copy.deepcopy(self.output_schema)
        if self.annotations is not None:
            entry["annotations"] = copy.deepcopy(self.annotations)
        if self.title is not None:
            entry["title"] = self.title
        if self.icons is not None:
            entry["icons"] = copy.deepcopy(self.icons)
        merged_meta = _build_wire_meta(self.meta, self.version)
        if merged_meta is not None:
            entry["_meta"] = merged_meta
        return entry


class ResourceDescriptor(msgspec.Struct, frozen=True, kw_only=True):
    """Immutable descriptor representing one static MCP resource."""

    uri: str
    """Concrete MCP resource URI."""
    name: str
    """Logical resource name."""
    description: str = ""
    """Human-readable resource description."""
    mime_type: str = "application/json"
    """Advertised MIME type."""
    title: str | None = None
    """Optional human-readable display title."""
    icons: list[dict[str, Any]] | None = None
    """Optional icon descriptor objects."""
    meta: dict[str, Any] | None = None
    """Optional MCP `_meta` mapping."""
    version: str | None = None
    """Optional primitive version identifier."""
    tags: tuple[str, ...] = ()
    """Immutable tag tuple."""
    source_provider: str | None = None
    """Name of the originating provider."""
    original_uri: str | None = None
    """Original upstream URI prior to namespacing."""

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Render this descriptor as a deep-copied MCP `resources/list` wire dict."""
        entry: dict[str, Any] = {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }
        if self.title is not None:
            entry["title"] = self.title
        if self.icons is not None:
            entry["icons"] = copy.deepcopy(self.icons)
        merged_meta = _build_wire_meta(self.meta, self.version)
        if merged_meta is not None:
            entry["_meta"] = merged_meta
        return entry


class ResourceTemplateDescriptor(msgspec.Struct, frozen=True, kw_only=True):
    """Immutable descriptor representing one RFC 6570 resource URI template."""

    uri_template: str
    """RFC 6570 Level 1 URI template."""
    name: str
    """Logical template name."""
    description: str = ""
    """Human-readable template description."""
    mime_type: str = "application/json"
    """Advertised MIME type."""
    title: str | None = None
    """Optional human-readable display title."""
    icons: list[dict[str, Any]] | None = None
    """Optional icon descriptor objects."""
    meta: dict[str, Any] | None = None
    """Optional MCP `_meta` mapping."""
    version: str | None = None
    """Optional primitive version identifier."""
    tags: tuple[str, ...] = ()
    """Immutable tag tuple."""
    source_provider: str | None = None
    """Name of the originating provider."""
    original_template: str | None = None
    """Original upstream template prior to namespacing."""

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Render this descriptor as a deep-copied MCP `resources/templates/list` wire dict."""
        entry: dict[str, Any] = {
            "uriTemplate": self.uri_template,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }
        if self.title is not None:
            entry["title"] = self.title
        if self.icons is not None:
            entry["icons"] = copy.deepcopy(self.icons)
        merged_meta = _build_wire_meta(self.meta, self.version)
        if merged_meta is not None:
            entry["_meta"] = merged_meta
        return entry


class PromptDescriptor(msgspec.Struct, frozen=True, kw_only=True):
    """Immutable descriptor representing one MCP prompt."""

    name: str
    """Unique MCP prompt identifier."""
    title: str | None = None
    """Optional human-readable display title."""
    description: str | None = None
    """Optional LLM-facing prompt description."""
    arguments: list[dict[str, Any]] | None = None
    """Optional list of prompt argument definitions."""
    icons: list[dict[str, Any]] | None = None
    """Optional icon descriptor objects."""
    meta: dict[str, Any] | None = None
    """Optional MCP `_meta` mapping."""
    version: str | None = None
    """Optional primitive version identifier."""
    tags: tuple[str, ...] = ()
    """Immutable tag tuple."""
    source_provider: str | None = None
    """Name of the originating provider."""
    original_name: str | None = None
    """Original upstream prompt name prior to renaming."""

    def to_mcp_dict(self) -> "dict[str, Any]":
        """Render this descriptor as a deep-copied MCP `prompts/list` wire dict."""
        entry: dict[str, Any] = {"name": self.name}
        if self.title is not None:
            entry["title"] = self.title
        if self.description is not None:
            entry["description"] = self.description
        if self.arguments is not None:
            entry["arguments"] = copy.deepcopy(self.arguments)
        if self.icons is not None:
            entry["icons"] = copy.deepcopy(self.icons)
        merged_meta = _build_wire_meta(self.meta, self.version)
        if merged_meta is not None:
            entry["_meta"] = merged_meta
        return entry


def _tool_descriptor_from_dict(
    item: "Mapping[str, Any]",
    *,
    source_provider: "str",
    tags: "tuple[str, ...]" = (),
) -> "ToolDescriptor | None":
    """Convert one MCP `tools/list` wire dict into a `ToolDescriptor`."""
    raw_name = item.get("name")
    if not isinstance(raw_name, str) or not raw_name:
        return None
    raw_desc = item.get("description")
    description = raw_desc if isinstance(raw_desc, str) else ""
    raw_input = item.get("inputSchema")
    input_schema: dict[str, Any] = (
        copy.deepcopy(dict(raw_input)) if isinstance(raw_input, Mapping) else {"type": "object", "properties": {}}
    )
    raw_output = item.get("outputSchema")
    output_schema = copy.deepcopy(dict(raw_output)) if isinstance(raw_output, Mapping) else None
    raw_annotations = item.get("annotations")
    annotations = copy.deepcopy(dict(raw_annotations)) if isinstance(raw_annotations, Mapping) else None
    raw_title = item.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    raw_icons = item.get("icons")
    icons = (
        [copy.deepcopy(dict(icon)) for icon in raw_icons if isinstance(icon, Mapping)]
        if isinstance(raw_icons, list)
        else None
    )
    meta, version = _extract_meta_and_version(item.get("_meta"))
    return ToolDescriptor(
        name=raw_name,
        description=description,
        input_schema=input_schema,
        output_schema=output_schema,
        annotations=annotations,
        title=title,
        icons=icons,
        meta=meta,
        version=version,
        tags=tags,
        source_provider=source_provider,
        original_name=raw_name,
    )


def _resource_descriptor_from_dict(
    item: "Mapping[str, Any]",
    *,
    source_provider: "str",
    tags: "tuple[str, ...]" = (),
) -> "ResourceDescriptor | None":
    """Convert one MCP `resources/list` wire dict into a `ResourceDescriptor`."""
    raw_uri = item.get("uri")
    if not isinstance(raw_uri, str) or not raw_uri:
        return None
    raw_name = item.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else raw_uri
    raw_desc = item.get("description")
    description = raw_desc if isinstance(raw_desc, str) else ""
    raw_mime = item.get("mimeType")
    mime_type = raw_mime if isinstance(raw_mime, str) and raw_mime else "application/json"
    raw_title = item.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    raw_icons = item.get("icons")
    icons = (
        [copy.deepcopy(dict(icon)) for icon in raw_icons if isinstance(icon, Mapping)]
        if isinstance(raw_icons, list)
        else None
    )
    meta, version = _extract_meta_and_version(item.get("_meta"))
    return ResourceDescriptor(
        uri=raw_uri,
        name=name,
        description=description,
        mime_type=mime_type,
        title=title,
        icons=icons,
        meta=meta,
        version=version,
        tags=tags,
        source_provider=source_provider,
        original_uri=raw_uri,
    )


def _template_descriptor_from_dict(
    item: "Mapping[str, Any]",
    *,
    source_provider: "str",
    tags: "tuple[str, ...]" = (),
) -> "ResourceTemplateDescriptor | None":
    """Convert one MCP `resources/templates/list` wire dict into a `ResourceTemplateDescriptor`."""
    raw_template = item.get("uriTemplate")
    if not isinstance(raw_template, str) or not raw_template:
        return None
    raw_name = item.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else raw_template
    raw_desc = item.get("description")
    description = raw_desc if isinstance(raw_desc, str) else ""
    raw_mime = item.get("mimeType")
    mime_type = raw_mime if isinstance(raw_mime, str) and raw_mime else "application/json"
    raw_title = item.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    raw_icons = item.get("icons")
    icons = (
        [copy.deepcopy(dict(icon)) for icon in raw_icons if isinstance(icon, Mapping)]
        if isinstance(raw_icons, list)
        else None
    )
    meta, version = _extract_meta_and_version(item.get("_meta"))
    return ResourceTemplateDescriptor(
        uri_template=raw_template,
        name=name,
        description=description,
        mime_type=mime_type,
        title=title,
        icons=icons,
        meta=meta,
        version=version,
        tags=tags,
        source_provider=source_provider,
        original_template=raw_template,
    )


def _prompt_descriptor_from_dict(
    item: "Mapping[str, Any]",
    *,
    source_provider: "str",
    tags: "tuple[str, ...]" = (),
) -> "PromptDescriptor | None":
    """Convert one MCP `prompts/list` wire dict into a `PromptDescriptor`."""
    raw_name = item.get("name")
    if not isinstance(raw_name, str) or not raw_name:
        return None
    raw_title = item.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    raw_desc = item.get("description")
    description = raw_desc if isinstance(raw_desc, str) else None
    raw_args = item.get("arguments")
    arguments = (
        [copy.deepcopy(dict(arg)) for arg in raw_args if isinstance(arg, Mapping)]
        if isinstance(raw_args, list)
        else None
    )
    raw_icons = item.get("icons")
    icons = (
        [copy.deepcopy(dict(icon)) for icon in raw_icons if isinstance(icon, Mapping)]
        if isinstance(raw_icons, list)
        else None
    )
    meta, version = _extract_meta_and_version(item.get("_meta"))
    return PromptDescriptor(
        name=raw_name,
        title=title,
        description=description,
        arguments=arguments,
        icons=icons,
        meta=meta,
        version=version,
        tags=tags,
        source_provider=source_provider,
        original_name=raw_name,
    )


@runtime_checkable
class RemoteMCPClient(Protocol):
    """Structural protocol satisfied by `MCPStreamableHTTPClient` and all `MCPClientTransport` clients."""

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Send an MCP JSON-RPC request and return its result mapping."""
        ...


@runtime_checkable
class Provider(Protocol):
    """Async source of MCP tools, resources, templates, and prompts."""

    @property
    def name(self) -> "str":
        """Logical identifier of this provider."""
        ...

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """Return tool descriptors exposed by this provider."""
        ...

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Invoke a tool by name and return an MCP `CallToolResult` mapping."""
        ...

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """Return static resource descriptors exposed by this provider."""
        ...

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """Return RFC 6570 resource URI template descriptors exposed by this provider."""
        ...

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Read a resource by concrete URI and return an MCP `ReadResourceResult` mapping."""
        ...

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """Return prompt descriptors exposed by this provider."""
        ...

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Render a prompt by name and return an MCP `GetPromptResult` mapping."""
        ...


LocalListToolsFn = Callable[["MCPRequestContext | None"], Awaitable["Sequence[ToolDescriptor]"]]
LocalCallToolFn = Callable[
    [str, dict[str, Any], "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
LocalListResourcesFn = Callable[["MCPRequestContext | None"], Awaitable["Sequence[ResourceDescriptor]"]]
LocalListTemplatesFn = Callable[["MCPRequestContext | None"], Awaitable["Sequence[ResourceTemplateDescriptor]"]]
LocalReadResourceFn = Callable[
    [str, "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
LocalListPromptsFn = Callable[["MCPRequestContext | None"], Awaitable["Sequence[PromptDescriptor]"]]
LocalGetPromptFn = Callable[
    [str, dict[str, str], "MCPRequestContext | None", "str | None", bool],
    Awaitable[dict[str, Any]],
]
ClientFactory = Callable[["MCPRequestContext | None"], "AbstractAsyncContextManager[RemoteMCPClient]"]
CloseCallback = Callable[[], Awaitable[None]]


class LocalProvider:
    """`Provider` delegating MCP operations to explicit async local callbacks."""

    __slots__ = (
        "_call_tool",
        "_get_prompt",
        "_list_prompts",
        "_list_resource_templates",
        "_list_resources",
        "_list_tools",
        "_name",
        "_read_resource",
    )

    def __init__(
        self,
        *,
        name: "str" = "local",
        list_tools: "LocalListToolsFn | None" = None,
        call_tool: "LocalCallToolFn | None" = None,
        list_resources: "LocalListResourcesFn | None" = None,
        list_resource_templates: "LocalListTemplatesFn | None" = None,
        read_resource: "LocalReadResourceFn | None" = None,
        list_prompts: "LocalListPromptsFn | None" = None,
        get_prompt: "LocalGetPromptFn | None" = None,
    ) -> "None":
        """Initialize `LocalProvider` with explicit async callbacks."""
        self._name = name
        self._list_tools = list_tools
        self._call_tool = call_tool
        self._list_resources = list_resources
        self._list_resource_templates = list_resource_templates
        self._read_resource = read_resource
        self._list_prompts = list_prompts
        self._get_prompt = get_prompt

    @property
    def name(self) -> "str":
        """Logical identifier of this local provider."""
        return self._name

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """Return tool descriptors produced by the bound local callback."""
        if self._list_tools is None:
            return ()
        return await self._list_tools(context)

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Dispatch a tool call to the bound callback forwarding `(version, exact_version)`."""
        if self._call_tool is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        return await self._call_tool(name, arguments, context, version, exact_version)

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """Return resource descriptors produced by the bound local callback."""
        if self._list_resources is None:
            return ()
        return await self._list_resources(context)

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """Return resource template descriptors produced by the bound local callback."""
        if self._list_resource_templates is None:
            return ()
        return await self._list_resource_templates(context)

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Dispatch a resource read to the bound callback forwarding `(version, exact_version)`."""
        if self._read_resource is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Resource not found: {uri}"))
        return await self._read_resource(uri, context, version, exact_version)

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """Return prompt descriptors produced by the bound local callback."""
        if self._list_prompts is None:
            return ()
        return await self._list_prompts(context)

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Dispatch a prompt lookup to the bound callback forwarding `(version, exact_version)`."""
        if self._get_prompt is None:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Prompt not found: {name}"))
        return await self._get_prompt(name, arguments, context, version, exact_version)


async def _collect_paginated_dicts(
    fetch_page: "Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]",
    item_key: "str",
) -> "list[dict[str, Any]]":
    """Follow `nextCursor` pagination with cycle detection up to `_MAX_PAGINATION_PAGES`."""
    collected: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, Any] = {"cursor": cursor} if cursor is not None else {}
        response = await fetch_page(params)
        raw_items = response.get(item_key)
        if isinstance(raw_items, list):
            collected.extend(dict(item) for item in raw_items if isinstance(item, Mapping))
        next_cursor = response.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return collected


def _build_child_context_and_meta(
    context: "MCPRequestContext | None",
    *,
    version: "str | None",
) -> "tuple[MCPRequestContext, dict[str, Any] | None]":
    """Build a child `MCPRequestContext` and optional outgoing `_meta` dict with version injected."""
    from litestar_mcp.mcp.service import MCPRequestContext

    base_context = context if context is not None else MCPRequestContext(client_id="anonymous", owner_id=None)
    if version is None:
        return base_context, None

    merged: dict[str, Any] = _unfreeze_meta(base_context.meta) if isinstance(base_context.meta, Mapping) else {}
    merged[VERSION_META_KEY] = version
    frozen_meta = cast("Mapping[str, Any]", _freeze_meta(merged))
    child_context = replace(base_context, meta=frozen_meta)
    return child_context, merged


def _context_with_version(
    context: "MCPRequestContext | None",
    version: "str | None",
) -> "MCPRequestContext | None":
    """Return a context carrying frozen `VERSION_META_KEY` when `version` is specified."""
    if version is None:
        return context
    if context is None:
        child_context, _ = _build_child_context_and_meta(None, version=version)
        return child_context
    if is_dataclass(context) and not isinstance(context, type):
        merged: dict[str, Any] = _unfreeze_meta(context.meta) if isinstance(context.meta, Mapping) else {}
        merged[VERSION_META_KEY] = version
        frozen_meta = cast("Mapping[str, Any]", _freeze_meta(merged))
        return replace(context, meta=frozen_meta)
    return context


class MountedServerProvider:
    """`Provider` exposing a mounted `MCP` or `LitestarMCP` server in-process."""

    __slots__ = ("_name", "_server")

    def __init__(self, server: "MCP | LitestarMCP", *, name: "str | None" = None) -> "None":
        """Initialize `MountedServerProvider` wrapping an `MCP` or `LitestarMCP` server."""
        from litestar_mcp.mcp.app import MCP
        from litestar_mcp.mcp.plugin import LitestarMCP

        raw_server: Any = server
        if not isinstance(raw_server, (MCP, LitestarMCP)):
            msg = f"MountedServerProvider requires an MCP or LitestarMCP instance, got {type(raw_server).__name__}"
            raise TypeError(msg)
        self._server = server
        config_name = raw_server.config.name
        resolved_name = (
            name if name is not None else (config_name if isinstance(config_name, str) and config_name else "mounted")
        )
        self._name = resolved_name

    @property
    def name(self) -> "str":
        """Logical identifier of this mounted server provider."""
        return self._name

    @property
    def server(self) -> "MCP | LitestarMCP":
        """Mounted child `MCP` or `LitestarMCP` instance."""
        return self._server

    def _resolve_service(self) -> "MCPHandlerService":
        """Resolve a live `MCPHandlerService` for the mounted child server at call time."""
        from litestar_mcp.mcp.app import MCP
        from litestar_mcp.mcp.plugin import LitestarMCP
        from litestar_mcp.mcp.service import MCPHandlerService

        server: Any = self._server
        if isinstance(server, MCP):
            app_ref = server.app
            plugin = server.plugin
        elif isinstance(server, LitestarMCP):
            plugin = server
            attached_app = getattr(plugin, "_app", None)
            if attached_app is None:
                msg = "Mounted LitestarMCP plugin is not attached to a Litestar application"
                raise RuntimeError(msg)
            app_ref = attached_app
        else:
            msg = f"Unsupported mounted server type: {type(server).__name__}"
            raise TypeError(msg)

        return MCPHandlerService(
            config=plugin.config,
            discovered_tools=plugin.discovered_tools,
            discovered_resources=plugin.discovered_resources,
            discovered_prompts=plugin.discovered_prompts,
            app_ref=app_ref,
            registry=plugin.registry,
            task_store=plugin.task_store,
            skill_catalog=plugin.skill_catalog,
        )

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """Collect all unpaginated tool descriptors from the mounted child server."""
        service = self._resolve_service()
        child_context, _ = _build_child_context_and_meta(context, version=None)
        collect_fn = getattr(service, "collect_tool_descriptors", None)
        if callable(collect_fn):
            raw = collect_fn(child_context)
            descriptors = cast("Sequence[ToolDescriptor]", await raw if inspect.isawaitable(raw) else raw)
            return [msgspec.structs.replace(desc, source_provider=self._name) for desc in descriptors]
        from litestar_mcp.utils import handler_tags

        items = await _collect_paginated_dicts(lambda params: service.tools_list(params, child_context), "tools")
        parsed_descriptors: list[ToolDescriptor] = []
        for item in items:
            entry_name = item.get("name")
            handler = service.discovered_tools.get(entry_name) if isinstance(entry_name, str) else None
            tags = tuple(sorted(handler_tags(handler))) if handler is not None else ()
            desc = _tool_descriptor_from_dict(item, source_provider=self._name, tags=tags)
            if desc is not None:
                parsed_descriptors.append(desc)
        return parsed_descriptors

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Invoke a tool on the mounted child server, propagating context identity and version metadata."""
        service = self._resolve_service()
        child_context, outgoing_meta = _build_child_context_and_meta(context, version=version)
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments)}
        if outgoing_meta is not None:
            params["_meta"] = outgoing_meta
        return await service.tools_call(params, child_context)

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """Collect all unpaginated static resource descriptors from the mounted child server."""
        service = self._resolve_service()
        child_context, _ = _build_child_context_and_meta(context, version=None)
        collect_fn = getattr(service, "collect_resource_descriptors", None)
        if callable(collect_fn):
            raw = collect_fn(child_context)
            descriptors = cast("Sequence[ResourceDescriptor]", await raw if inspect.isawaitable(raw) else raw)
            return [msgspec.structs.replace(desc, source_provider=self._name) for desc in descriptors]
        from litestar_mcp.utils import handler_tags

        items = await _collect_paginated_dicts(
            lambda params: service.resources_list(params, child_context), "resources"
        )
        parsed_descriptors: list[ResourceDescriptor] = []
        for item in items:
            entry_name = item.get("name")
            handler = service.discovered_resources.get(entry_name) if isinstance(entry_name, str) else None
            tags = tuple(sorted(handler_tags(handler))) if handler is not None else ()
            desc = _resource_descriptor_from_dict(item, source_provider=self._name, tags=tags)
            if desc is not None:
                parsed_descriptors.append(desc)
        return parsed_descriptors

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """Collect all unpaginated resource template descriptors from the mounted child server."""
        service = self._resolve_service()
        child_context, _ = _build_child_context_and_meta(context, version=None)
        collect_fn = getattr(service, "collect_template_descriptors", None)
        if callable(collect_fn):
            raw = collect_fn(child_context)
            descriptors = cast("Sequence[ResourceTemplateDescriptor]", await raw if inspect.isawaitable(raw) else raw)
            return [msgspec.structs.replace(desc, source_provider=self._name) for desc in descriptors]
        from litestar_mcp.utils import handler_tags

        items = await _collect_paginated_dicts(
            lambda params: service.resources_templates_list(params, child_context),
            "resourceTemplates",
        )
        templates_map = service.registry.templates if service.registry is not None else {}
        parsed_descriptors: list[ResourceTemplateDescriptor] = []
        for item in items:
            entry_name = item.get("name")
            tmpl = templates_map.get(entry_name) if isinstance(entry_name, str) else None
            tags = tuple(sorted(handler_tags(tmpl.handler))) if tmpl is not None else ()
            desc = _template_descriptor_from_dict(item, source_provider=self._name, tags=tags)
            if desc is not None:
                parsed_descriptors.append(desc)
        return parsed_descriptors

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Read a resource on the mounted child server, propagating context identity and version metadata."""
        service = self._resolve_service()
        child_context, outgoing_meta = _build_child_context_and_meta(context, version=version)
        params: dict[str, Any] = {"uri": uri}
        if outgoing_meta is not None:
            params["_meta"] = outgoing_meta
        return await service.resources_read(params, child_context)

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """Collect all unpaginated prompt descriptors from the mounted child server."""
        service = self._resolve_service()
        child_context, _ = _build_child_context_and_meta(context, version=None)
        collect_fn = getattr(service, "collect_prompt_descriptors", None)
        if callable(collect_fn):
            raw = collect_fn(child_context)
            descriptors = cast("Sequence[PromptDescriptor]", await raw if inspect.isawaitable(raw) else raw)
            return [msgspec.structs.replace(desc, source_provider=self._name) for desc in descriptors]
        from litestar_mcp.utils import handler_tags

        items = await _collect_paginated_dicts(lambda params: service.prompts_list(params, child_context), "prompts")
        parsed_descriptors: list[PromptDescriptor] = []
        for item in items:
            entry_name = item.get("name")
            reg = service.discovered_prompts.get(entry_name) if isinstance(entry_name, str) else None
            tags = tuple(sorted(handler_tags(reg.handler))) if reg is not None and reg.handler is not None else ()
            desc = _prompt_descriptor_from_dict(item, source_provider=self._name, tags=tags)
            if desc is not None:
                parsed_descriptors.append(desc)
        return parsed_descriptors

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Render a prompt on the mounted child server, propagating context identity and version metadata."""
        service = self._resolve_service()
        child_context, outgoing_meta = _build_child_context_and_meta(context, version=version)
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments)}
        if outgoing_meta is not None:
            params["_meta"] = outgoing_meta
        return await service.prompts_get(params, child_context)

    async def close(self) -> "None":
        """Close any child providers on the mounted server defining a `close()` method."""
        plugin = getattr(self._server, "plugin", self._server)
        registry = getattr(plugin, "registry", None)
        child_providers = getattr(registry, "providers", ()) if registry is not None else ()
        for child_provider in child_providers:
            close_fn = getattr(child_provider, "close", None)
            if not callable(close_fn):
                continue
            try:
                result = close_fn()
                if inspect.isawaitable(result):
                    await result
            except (OSError, RuntimeError, LitestarMCPError, ValueError):
                _logger.warning(
                    "Failed to close mounted child provider %r",
                    getattr(child_provider, "name", child_provider),
                    exc_info=True,
                )


async def _call_remote(
    client: "RemoteMCPClient",
    method: "str",
    params: "dict[str, Any]",
) -> "dict[str, Any]":
    """Execute one remote JSON-RPC request, mapping coded `MCPClientError` to `JSONRPCErrorException`."""
    try:
        return await client.request(method, params)
    except LitestarMCPError as exc:
        from litestar_mcp.mcp.client import MCPClientError

        if isinstance(exc, MCPClientError) and isinstance(exc.code, int) and not isinstance(exc.code, bool):
            raise JSONRPCErrorException(JSONRPCError(code=exc.code, message=str(exc), data=exc.data)) from exc
        raise


class ProxyProvider:
    """`Provider` forwarding MCP operations to a remote server via `RemoteMCPClient`."""

    __slots__ = ("_client", "_client_factory", "_closed", "_name", "_on_close")

    def __init__(
        self,
        client: "RemoteMCPClient | ClientFactory",
        *,
        name: "str" = "proxy",
        on_close: "CloseCallback | None" = None,
    ) -> "None":
        """Initialize `ProxyProvider` with a `RemoteMCPClient` or request-scoped async client factory."""
        raw_client: Any = client
        if isinstance(raw_client, RemoteMCPClient):
            self._client: RemoteMCPClient | None = raw_client
            self._client_factory: ClientFactory | None = None
        elif callable(raw_client):
            self._client = None
            self._client_factory = cast("ClientFactory", raw_client)
        else:
            msg = (
                f"ProxyProvider requires a RemoteMCPClient or client factory callable, got {type(raw_client).__name__}"
            )
            raise TypeError(msg)
        self._name = name
        self._on_close = on_close
        self._closed = False

    @property
    def name(self) -> "str":
        """Logical identifier of this proxy provider."""
        return self._name

    @contextlib.asynccontextmanager
    async def _open_client(self, context: "MCPRequestContext | None") -> "AsyncIterator[RemoteMCPClient]":
        """Yield the active `RemoteMCPClient` for one proxied operation."""
        if self._client is not None:
            yield self._client
            return
        if self._client_factory is None:
            msg = "ProxyProvider has no configured client or client factory"
            raise RuntimeError(msg)
        async with self._client_factory(context) as active_client:
            yield active_client

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """Fetch all paginated tools from the remote server and map them to `ToolDescriptor`s."""
        async with self._open_client(context) as active_client:
            items = await _collect_paginated_dicts(
                lambda params: _call_remote(active_client, "tools/list", params),
                "tools",
            )
        parsed = [_tool_descriptor_from_dict(item, source_provider=self._name) for item in items]
        return [desc for desc in parsed if desc is not None]

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Forward a `tools/call` request, preserving `content`, `structuredContent`, `isError`, and `_meta`."""
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments)}
        if version is not None:
            params["_meta"] = {VERSION_META_KEY: version}
        async with self._open_client(context) as active_client:
            return await _call_remote(active_client, "tools/call", params)

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """Fetch all paginated resources from the remote server and map them to `ResourceDescriptor`s."""
        async with self._open_client(context) as active_client:
            items = await _collect_paginated_dicts(
                lambda params: _call_remote(active_client, "resources/list", params),
                "resources",
            )
        parsed = [_resource_descriptor_from_dict(item, source_provider=self._name) for item in items]
        return [desc for desc in parsed if desc is not None]

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """Fetch all paginated resource templates from the remote server."""
        async with self._open_client(context) as active_client:
            items = await _collect_paginated_dicts(
                lambda params: _call_remote(active_client, "resources/templates/list", params),
                "resourceTemplates",
            )
        parsed = [_template_descriptor_from_dict(item, source_provider=self._name) for item in items]
        return [desc for desc in parsed if desc is not None]

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Forward a `resources/read` request with optional version metadata."""
        params: dict[str, Any] = {"uri": uri}
        if version is not None:
            params["_meta"] = {VERSION_META_KEY: version}
        async with self._open_client(context) as active_client:
            return await _call_remote(active_client, "resources/read", params)

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """Fetch all paginated prompts from the remote server and map them to `PromptDescriptor`s."""
        async with self._open_client(context) as active_client:
            items = await _collect_paginated_dicts(
                lambda params: _call_remote(active_client, "prompts/list", params),
                "prompts",
            )
        parsed = [_prompt_descriptor_from_dict(item, source_provider=self._name) for item in items]
        return [desc for desc in parsed if desc is not None]

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
    ) -> "dict[str, Any]":
        """Forward a `prompts/get` request with optional version metadata."""
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments)}
        if version is not None:
            params["_meta"] = {VERSION_META_KEY: version}
        async with self._open_client(context) as active_client:
            return await _call_remote(active_client, "prompts/get", params)

    async def close(self) -> "None":
        """Run any configured cleanup callback once inside a shielded cancel scope."""
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            with anyio.CancelScope(shield=True):
                await self._on_close()


def _method_accepts_exact_version(method: "Any") -> "bool":
    """Return `True` when `method` accepts an `exact_version` keyword parameter."""
    try:
        sig = inspect.signature(method)
    except (TypeError, ValueError):
        return False
    if "exact_version" in sig.parameters:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())


async def _dispatch_provider_tool(
    provider: "Provider",
    name: "str",
    arguments: "dict[str, Any]",
    context: "MCPRequestContext | None",
    version: "str | None",
    exact_version: "bool",
) -> "dict[str, Any]":
    """Invoke `provider.call_tool`, forwarding `exact_version` when accepted."""
    if isinstance(provider, (LocalProvider, ScopedProvider)) or _method_accepts_exact_version(provider.call_tool):
        return cast(
            "dict[str, Any]",
            await cast("Any", provider.call_tool)(
                name,
                arguments,
                context,
                version=version,
                exact_version=exact_version,
            ),
        )
    return await provider.call_tool(name, arguments, context, version=version)


async def _dispatch_provider_resource(
    provider: "Provider",
    uri: "str",
    context: "MCPRequestContext | None",
    version: "str | None",
    exact_version: "bool",
) -> "dict[str, Any]":
    """Invoke `provider.read_resource`, forwarding `exact_version` when accepted."""
    if isinstance(provider, (LocalProvider, ScopedProvider)) or _method_accepts_exact_version(provider.read_resource):
        return cast(
            "dict[str, Any]",
            await cast("Any", provider.read_resource)(
                uri,
                context,
                version=version,
                exact_version=exact_version,
            ),
        )
    return await provider.read_resource(uri, context, version=version)


async def _dispatch_provider_prompt(
    provider: "Provider",
    name: "str",
    arguments: "dict[str, str]",
    context: "MCPRequestContext | None",
    version: "str | None",
    exact_version: "bool",
) -> "dict[str, Any]":
    """Invoke `provider.get_prompt`, forwarding `exact_version` when accepted."""
    if isinstance(provider, (LocalProvider, ScopedProvider)) or _method_accepts_exact_version(provider.get_prompt):
        return cast(
            "dict[str, Any]",
            await cast("Any", provider.get_prompt)(
                name,
                arguments,
                context,
                version=version,
                exact_version=exact_version,
            ),
        )
    return await provider.get_prompt(name, arguments, context, version=version)


class ScopedProvider:
    """`Provider` wrapper applying provider-local transforms lazily via `litestar_mcp.mcp.transforms`."""

    __slots__ = ("_name", "_provider", "_transforms")

    def __init__(
        self,
        provider: "Provider",
        transforms: "Sequence[Any]" = (),
        *,
        name: "str | None" = None,
    ) -> "None":
        """Initialize `ScopedProvider` with a wrapped `Provider` and ordered local transforms."""
        raw_provider: Any = provider
        if not isinstance(raw_provider, Provider):
            msg = f"ScopedProvider requires a Provider instance, got {type(raw_provider).__name__}"
            raise TypeError(msg)
        raw_transforms: Any = transforms
        if isinstance(raw_transforms, (str, bytes)):
            msg = "transforms must be a sequence of Transform instances, not str or bytes"
            raise TypeError(msg)
        self._provider = provider
        self._transforms: tuple[Any, ...] = tuple(transforms)
        self._name = name if name is not None else provider.name

    @property
    def name(self) -> "str":
        """Logical identifier of this scoped provider."""
        return self._name

    @property
    def provider(self) -> "Provider":
        """Underlying wrapped `Provider`."""
        return self._provider

    @property
    def transforms(self) -> "tuple[Any, ...]":
        """Ordered tuple of provider-local transforms applied by this wrapper."""
        return self._transforms

    async def list_tools(self, context: "MCPRequestContext | None" = None) -> "Sequence[ToolDescriptor]":
        """List wrapped tools and apply provider-local tool transforms."""
        raw = await self._provider.list_tools(context)
        if not self._transforms:
            return raw
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        return cast("list[ToolDescriptor]", await transforms_mod.apply_tool_transforms(self._transforms, raw, context))

    async def call_tool(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Invoke a wrapped tool through the provider-local transform pipeline."""
        if not self._transforms:
            return await _dispatch_provider_tool(self._provider, name, arguments, context, version, exact_version)
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        effective_context = _context_with_version(context, version)

        async def _terminal(
            resolved_name: "str",
            resolved_args: "dict[str, Any]",
            resolved_ctx: "MCPRequestContext | None",
            selected_version: "str | None",
            has_selected_version: "bool",
        ) -> "dict[str, Any]":
            effective_version = selected_version if has_selected_version else version
            effective_exact = has_selected_version or exact_version
            return await _dispatch_provider_tool(
                self._provider,
                resolved_name,
                resolved_args,
                resolved_ctx,
                effective_version,
                effective_exact,
            )

        return cast(
            "dict[str, Any]",
            await transforms_mod.run_tool_call_pipeline(
                self._transforms,
                name,
                arguments,
                effective_context,
                _terminal,
                list_tools=self._provider.list_tools,
            ),
        )

    async def list_resources(self, context: "MCPRequestContext | None" = None) -> "Sequence[ResourceDescriptor]":
        """List wrapped resources and apply provider-local resource transforms."""
        raw = await self._provider.list_resources(context)
        if not self._transforms:
            return raw
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        return cast(
            "list[ResourceDescriptor]",
            await transforms_mod.apply_resource_transforms(self._transforms, raw, context),
        )

    async def list_resource_templates(
        self, context: "MCPRequestContext | None" = None
    ) -> "Sequence[ResourceTemplateDescriptor]":
        """List wrapped resource templates and apply provider-local template transforms."""
        raw = await self._provider.list_resource_templates(context)
        if not self._transforms:
            return raw
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        return cast(
            "list[ResourceTemplateDescriptor]",
            await transforms_mod.apply_template_transforms(self._transforms, raw, context),
        )

    async def read_resource(
        self,
        uri: "str",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Read a wrapped resource through the provider-local transform pipeline."""
        if not self._transforms:
            return await _dispatch_provider_resource(self._provider, uri, context, version, exact_version)
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        effective_context = _context_with_version(context, version)

        async def _terminal(
            resolved_uri: "str",
            resolved_ctx: "MCPRequestContext | None",
            selected_version: "str | None",
            has_selected_version: "bool",
        ) -> "dict[str, Any]":
            effective_version = selected_version if has_selected_version else version
            effective_exact = has_selected_version or exact_version
            return await _dispatch_provider_resource(
                self._provider,
                resolved_uri,
                resolved_ctx,
                effective_version,
                effective_exact,
            )

        return cast(
            "dict[str, Any]",
            await transforms_mod.run_resource_read_pipeline(
                self._transforms,
                uri,
                effective_context,
                _terminal,
                list_resources=self._provider.list_resources,
                list_resource_templates=self._provider.list_resource_templates,
            ),
        )

    async def list_prompts(self, context: "MCPRequestContext | None" = None) -> "Sequence[PromptDescriptor]":
        """List wrapped prompts and apply provider-local prompt transforms."""
        raw = await self._provider.list_prompts(context)
        if not self._transforms:
            return raw
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        return cast(
            "list[PromptDescriptor]",
            await transforms_mod.apply_prompt_transforms(self._transforms, raw, context),
        )

    async def get_prompt(
        self,
        name: "str",
        arguments: "dict[str, str]",
        context: "MCPRequestContext | None" = None,
        *,
        version: "str | None" = None,
        exact_version: "bool" = False,
    ) -> "dict[str, Any]":
        """Render a wrapped prompt through the provider-local transform pipeline."""
        if not self._transforms:
            return await _dispatch_provider_prompt(self._provider, name, arguments, context, version, exact_version)
        transforms_mod = importlib.import_module("litestar_mcp.mcp.transforms")
        effective_context = _context_with_version(context, version)

        async def _terminal(
            resolved_name: "str",
            resolved_args: "dict[str, str]",
            resolved_ctx: "MCPRequestContext | None",
            selected_version: "str | None",
            has_selected_version: "bool",
        ) -> "dict[str, Any]":
            effective_version = selected_version if has_selected_version else version
            effective_exact = has_selected_version or exact_version
            return await _dispatch_provider_prompt(
                self._provider,
                resolved_name,
                resolved_args,
                resolved_ctx,
                effective_version,
                effective_exact,
            )

        return cast(
            "dict[str, Any]",
            await transforms_mod.run_prompt_get_pipeline(
                self._transforms,
                name,
                arguments,
                effective_context,
                _terminal,
                list_prompts=self._provider.list_prompts,
            ),
        )

    async def close(self) -> "None":
        """Close the wrapped provider when it defines a `close()` method."""
        close_fn = getattr(self._provider, "close", None)
        if callable(close_fn):
            result = close_fn()
            if inspect.isawaitable(result):
                await result

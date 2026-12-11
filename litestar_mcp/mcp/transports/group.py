"""Multi-server MCP client aggregator with collision-checked primitive namespacing."""

import asyncio
import copy
import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

import anyio

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND
from litestar_mcp.mcp.client import MCPClientError
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION
from litestar_mcp.mcp.transports.base import MCPClientTransport
from litestar_mcp.utils import match_uri

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from typing_extensions import Self

_T = TypeVar("_T")

__all__ = (
    "ClientGroup",
    "ToolNamespaceCollisionError",
)

_logger = logging.getLogger(__name__)
_SERVER_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SCHEMELESS_URI_SCHEME = "mcp-group"
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_EXC_INFO_LEN = 3


def _validate_server_name(name: "Any") -> "str":
    """Validate that `name` is a non-empty logical server identifier matching `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`."""
    if not isinstance(name, str) or _SERVER_NAME_RE.match(name) is None:
        msg = f"Invalid MCP server name {name!r}: must match ^[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}$"
        raise ValueError(msg)
    return name


def _validate_separator(separator: "Any") -> "str":
    """Validate that `separator` is a non-empty string without whitespace or control characters."""
    if (
        not isinstance(separator, str)
        or not separator
        or any(ch.isspace() or ord(ch) < _MIN_PRINTABLE_ASCII or ord(ch) == _ASCII_DEL for ch in separator)
    ):
        msg = f"Invalid ClientGroup separator {separator!r}: must be non-empty without whitespace or control characters"
        raise ValueError(msg)
    return separator


def _has_uri_scheme(uri: "str") -> "bool":
    """Return `True` when `uri` contains a non-empty `<scheme>://` prefix."""
    return uri.find("://") > 0


def _namespace_uri(server_name: "str", uri: "str") -> "str":
    """Apply reversible `{scheme}://{server}/{rest}` or `mcp-group://{server}/{uri}` namespacing."""
    if _has_uri_scheme(uri):
        scheme, rest = uri.split("://", 1)
        return f"{scheme}://{server_name}/{rest}"
    return f"{_SCHEMELESS_URI_SCHEME}://{server_name}/{uri}"


def _unwrap_uri(server_name: "str", namespaced_uri: "str", *, had_scheme: "bool") -> "str | None":
    """Reverse `_namespace_uri` back to the child server's original URI, or `None` on mismatch."""
    if not had_scheme:
        prefix = f"{_SCHEMELESS_URI_SCHEME}://{server_name}/"
        if namespaced_uri.startswith(prefix):
            return namespaced_uri[len(prefix) :]
        return None
    if not _has_uri_scheme(namespaced_uri):
        return None
    scheme, rest = namespaced_uri.split("://", 1)
    server_prefix = f"{server_name}/"
    if not rest.startswith(server_prefix):
        return None
    return f"{scheme}://{rest[len(server_prefix) :]}"


def _safe_match_uri(template: "str", uri: "str") -> "bool":
    """Return `True` when `uri` matches RFC 6570 `template`, suppressing template syntax errors."""
    try:
        return match_uri(template, uri) is not None
    except ValueError:
        return False


async def _gather_children(coros: "Sequence[Coroutine[Any, Any, _T]]") -> "list[_T]":
    """Run child coroutines concurrently, cancelling and draining siblings on first failure."""
    if not coros:
        return []
    tasks = [asyncio.create_task(coro) for coro in coros]
    pending: set[asyncio.Task[_T]] = set(tasks)
    first_exc: BaseException | None = None
    try:
        while pending and first_exc is None:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                if task.cancelled():
                    if first_exc is None:
                        first_exc = asyncio.CancelledError()
                else:
                    exc = task.exception()
                    if exc is not None and first_exc is None:
                        first_exc = exc
            if first_exc is not None:
                for sibling in pending:
                    sibling.cancel()
                if pending:
                    with anyio.CancelScope(shield=True):
                        await asyncio.gather(*pending, return_exceptions=True)
    except BaseException:
        unfinished = [task for task in tasks if not task.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*unfinished, return_exceptions=True)
        raise
    if first_exc is not None:
        raise first_exc
    return [task.result() for task in tasks]


class ToolNamespaceCollisionError(LitestarMCPError, ValueError):
    """Raised when two servers in a `ClientGroup` produce the same namespaced primitive key."""


class ClientGroup:
    """Multi-server MCP client aggregator with collision-checked `{server}_{tool}` namespacing."""

    __slots__ = (
        "_clients",
        "_discovered_tools",
        "_entered_servers",
        "_owned_closeables",
        "_prompt_routes",
        "_prompts_populated",
        "_resource_routes",
        "_resources_populated",
        "_separator",
        "_strict_collisions",
        "_template_routes",
        "_templates_populated",
        "_tool_routes",
        "_tools_populated",
        "protocol_version",
        "server_capabilities",
        "server_info",
    )

    protocol_version: str
    """Representative protocol version string for the aggregated group."""
    server_capabilities: dict[str, Any]
    """Per-server capability map populated after `initialize()`."""
    server_info: dict[str, Any]
    """Per-server implementation info map populated after `initialize()`."""

    def __init__(
        self,
        clients: "Mapping[str, MCPClientTransport]",
        *,
        separator: "str" = "_",
        strict_collisions: "bool" = True,
        _owned_closeables: "Sequence[Any]" = (),
    ) -> "None":
        """Initialize `ClientGroup` with validated server names, transports, and collision rules.

        Args:
            clients: Mapping from logical server names to `MCPClientTransport` instances.
            separator: Non-empty whitespace-free string separating server name and tool/prompt names.
            strict_collisions: When `True`, raise `ToolNamespaceCollisionError` on any post-namespacing
                key collision; when `False`, log a warning and retain the first-registered entry.

        Raises:
            TypeError: If `clients` is not a mapping, any value does not satisfy `MCPClientTransport`,
                or `strict_collisions` is not a `bool`.
            ValueError: If any server name fails `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` or `separator` is invalid.
        """
        raw_clients: Any = clients
        if not isinstance(raw_clients, Mapping):
            msg = f"clients must be a mapping of server names to MCPClientTransport, got {type(raw_clients).__name__}"
            raise TypeError(msg)
        validated_separator = _validate_separator(separator)
        raw_strict: Any = strict_collisions
        if not isinstance(raw_strict, bool):
            msg = f"strict_collisions must be a bool, got {type(raw_strict).__name__}"
            raise TypeError(msg)

        validated_clients: dict[str, MCPClientTransport] = {}
        for raw_name, raw_client in clients.items():
            server_name = _validate_server_name(raw_name)
            client_obj: Any = raw_client
            if not isinstance(client_obj, MCPClientTransport):
                msg = (
                    f"Client for server {server_name!r} must satisfy MCPClientTransport, "
                    f"got {type(client_obj).__name__}"
                )
                raise TypeError(msg)
            validated_clients[server_name] = raw_client

        self._clients: dict[str, MCPClientTransport] = validated_clients
        self._separator: str = validated_separator
        self._strict_collisions: bool = strict_collisions
        self._owned_closeables: tuple[Any, ...] = tuple(_owned_closeables)
        self._entered_servers: list[str] = []
        self._discovered_tools: list[dict[str, Any]] = []
        self._tool_routes: dict[str, tuple[str, str]] = {}
        self._tools_populated: bool = False
        self._resource_routes: dict[str, tuple[str, str]] = {}
        self._resources_populated: bool = False
        self._template_routes: list[tuple[str, str, str]] = []
        self._templates_populated: bool = False
        self._prompt_routes: dict[str, tuple[str, str]] = {}
        self._prompts_populated: bool = False

        first_client = next(iter(validated_clients.values()), None)
        initial_version = first_client.protocol_version if first_client is not None else MCP_PROTOCOL_VERSION
        self.protocol_version = (
            initial_version if isinstance(initial_version, str) and initial_version.strip() else MCP_PROTOCOL_VERSION
        )
        self.server_capabilities = {}
        self.server_info = {}

    @property
    def clients(self) -> "dict[str, MCPClientTransport]":
        """Return a shallow copy of the server-name to `MCPClientTransport` mapping."""
        return dict(self._clients)

    @property
    def tools(self) -> "list[dict[str, Any]]":
        """Return a defensive copy of cached namespaced tool descriptors."""
        return copy.deepcopy(self._discovered_tools)

    async def __aenter__(self) -> "Self":
        """Enter every child transport, rolling back already-opened children if any child fails."""
        entered: list[str] = []
        try:
            for server_name, client in self._clients.items():
                await client.__aenter__()
                entered.append(server_name)
        except BaseException:
            with anyio.CancelScope(shield=True):
                for opened_name in reversed(entered):
                    try:
                        await self._clients[opened_name].__aexit__(None, None, None)
                    except Exception:
                        _logger.warning(
                            "Failed to roll back MCP client %r after startup failure",
                            opened_name,
                            exc_info=True,
                        )
                await self._close_owned_closeables()
            raise
        self._entered_servers = entered
        return self

    async def __aexit__(self, *exc: "object") -> "None":
        """Close all child transports inside a shielded cancel scope even if one raises."""
        await self._close_children(exc)

    async def close(self) -> "None":
        """Close all child transports inside a shielded cancel scope even if one raises."""
        await self._close_children((None, None, None))

    async def _close_owned_closeables(self) -> "None":
        """Close owned auxiliary resources such as factory-created `OAuthClientProvider` instances."""
        for closeable in reversed(self._owned_closeables):
            close_fn = getattr(closeable, "close", None) or getattr(closeable, "aclose", None)
            if not callable(close_fn):
                continue
            try:
                await cast("Callable[[], Awaitable[Any]]", close_fn)()
            except Exception:
                _logger.warning(
                    "Failed to close owned resource %s in ClientGroup",
                    type(closeable).__name__,
                    exc_info=True,
                )

    async def _close_children(self, exc_info: "tuple[object, ...]") -> "None":
        """Exit entered children or close non-entered children inside a shielded cancel scope."""
        entered_set = set(self._entered_servers)
        self._entered_servers = []
        normalized_exc: tuple[object, object, object] = (
            (exc_info[0], exc_info[1], exc_info[2]) if len(exc_info) == _EXC_INFO_LEN else (None, None, None)
        )
        with anyio.CancelScope(shield=True):
            for server_name, client in reversed(list(self._clients.items())):
                try:
                    if server_name in entered_set:
                        await client.__aexit__(*normalized_exc)
                    else:
                        await client.close()
                except Exception:
                    _logger.warning(
                        "Failed to close MCP client %r in ClientGroup",
                        server_name,
                        exc_info=True,
                    )
            await self._close_owned_closeables()

    async def initialize(self, *, capabilities: "Mapping[str, Any] | None" = None) -> "dict[str, Any]":
        """Initialize all child transports concurrently and record per-server capabilities and metadata.

        Args:
            capabilities: Optional client capability overrides forwarded to every child handshake.

        Returns:
            Dictionary mapping each logical server name to its raw initialization response.
        """
        self._reset_routes()
        if not self._clients:
            self.protocol_version = MCP_PROTOCOL_VERSION
            self.server_capabilities = {}
            self.server_info = {}
            return {}

        names = list(self._clients.keys())
        raw_results = await _gather_children(
            [self._clients[name].initialize(capabilities=capabilities) for name in names],
        )
        results: dict[str, Any] = {}
        per_server_caps: dict[str, Any] = {}
        per_server_info: dict[str, Any] = {}
        for name, result in zip(names, raw_results, strict=True):
            child = self._clients[name]
            results[name] = result
            if child.server_capabilities:
                per_server_caps[name] = dict(child.server_capabilities)
            elif isinstance(result, Mapping) and isinstance(result.get("capabilities"), Mapping):
                per_server_caps[name] = dict(result["capabilities"])
            else:
                per_server_caps[name] = {}

            if child.server_info:
                per_server_info[name] = dict(child.server_info)
            elif isinstance(result, Mapping) and isinstance(result.get("serverInfo"), Mapping):
                per_server_info[name] = dict(result["serverInfo"])
            elif isinstance(result, Mapping) and isinstance(result.get("_meta"), Mapping):
                meta_info = result["_meta"].get("io.modelcontextprotocol/serverInfo")
                per_server_info[name] = dict(meta_info) if isinstance(meta_info, Mapping) else {}
            else:
                per_server_info[name] = {}

        self.server_capabilities = per_server_caps
        self.server_info = per_server_info
        first_version = self._clients[names[0]].protocol_version
        self.protocol_version = (
            first_version if isinstance(first_version, str) and first_version.strip() else MCP_PROTOCOL_VERSION
        )
        return results

    async def notify(self, method: "str", params: "dict[str, Any] | None" = None) -> "None":
        """Broadcast a JSON-RPC 2.0 notification concurrently to every child client."""
        if not self._clients:
            return
        await _gather_children([client.notify(method, params) for client in self._clients.values()])

    async def list_tools(self) -> "list[dict[str, Any]]":
        """Aggregate tools from all servers with collision-checked `{server}{separator}{tool}` names.

        Returns:
            List of deep-copied tool descriptors carrying namespaced `"name"` values.

        Raises:
            ToolNamespaceCollisionError: If `strict_collisions=True` and two entries share a namespaced name.
        """
        names = list(self._clients.keys())
        per_server = await _gather_children([self._clients[name].list_tools() for name in names])
        aggregated: list[dict[str, Any]] = []
        routes: dict[str, tuple[str, str]] = {}
        for server_name, items in zip(names, per_server, strict=True):
            for raw_item in items:
                item: Any = raw_item
                if not isinstance(item, Mapping):
                    continue
                original_name = item.get("name")
                if not isinstance(original_name, str) or not original_name:
                    continue
                namespaced_name = f"{server_name}{self._separator}{original_name}"
                if not self._register_route(
                    routes,
                    namespaced_name,
                    server_name,
                    original_name,
                    kind="tool",
                ):
                    continue
                copied = copy.deepcopy(dict(item))
                copied["name"] = namespaced_name
                aggregated.append(copied)

        self._discovered_tools = aggregated
        self._tool_routes = routes
        self._tools_populated = True
        return copy.deepcopy(aggregated)

    async def call_tool(self, name: "str", arguments: "Mapping[str, Any] | None" = None) -> "Any":
        """Invoke a namespaced tool on its owning child server and return the extracted result.

        Args:
            name: Namespaced tool name (`{server}{separator}{tool}`).
            arguments: Optional tool argument mapping.

        Returns:
            Extracted tool result returned by the owning child's `call_tool`.

        Raises:
            MCPClientError: If `name` does not resolve to any known child tool.
        """
        server_name, original_name = await self._resolve_tool_route(name)
        return await self._clients[server_name].call_tool(original_name, arguments)

    async def list_resources(self) -> "list[dict[str, Any]]":
        """Aggregate static resources from all servers with reversible URI namespacing.

        Returns:
            List of deep-copied resource descriptors carrying namespaced `"uri"` values.

        Raises:
            ToolNamespaceCollisionError: If `strict_collisions=True` and two entries produce the same URI.
        """
        names = list(self._clients.keys())
        per_server = await _gather_children([self._clients[name].list_resources() for name in names])
        aggregated: list[dict[str, Any]] = []
        routes: dict[str, tuple[str, str]] = {}
        for server_name, items in zip(names, per_server, strict=True):
            for raw_item in items:
                item: Any = raw_item
                if not isinstance(item, Mapping):
                    continue
                original_uri = item.get("uri")
                if not isinstance(original_uri, str) or not original_uri:
                    continue
                namespaced_uri = _namespace_uri(server_name, original_uri)
                if not self._register_route(
                    routes,
                    namespaced_uri,
                    server_name,
                    original_uri,
                    kind="resource",
                ):
                    continue
                copied = copy.deepcopy(dict(item))
                copied["uri"] = namespaced_uri
                aggregated.append(copied)

        self._resource_routes = routes
        self._resources_populated = True
        return aggregated

    async def list_resource_templates(self) -> "list[dict[str, Any]]":
        """Aggregate RFC 6570 resource URI templates from all servers with reversible URI namespacing.

        Returns:
            List of deep-copied resource template descriptors carrying namespaced `"uriTemplate"` values.

        Raises:
            ToolNamespaceCollisionError: If `strict_collisions=True` and two templates collide.
        """
        names = list(self._clients.keys())
        per_server = await _gather_children([self._clients[name].list_resource_templates() for name in names])
        aggregated: list[dict[str, Any]] = []
        seen_templates: dict[str, tuple[str, str]] = {}
        template_routes: list[tuple[str, str, str]] = []
        for server_name, items in zip(names, per_server, strict=True):
            for raw_item in items:
                item: Any = raw_item
                if not isinstance(item, Mapping):
                    continue
                original_template = item.get("uriTemplate")
                if not isinstance(original_template, str) or not original_template:
                    continue
                namespaced_template = _namespace_uri(server_name, original_template)
                if not self._register_route(
                    seen_templates,
                    namespaced_template,
                    server_name,
                    original_template,
                    kind="resource template",
                ):
                    continue
                template_routes.append((namespaced_template, server_name, original_template))
                copied = copy.deepcopy(dict(item))
                copied["uriTemplate"] = namespaced_template
                aggregated.append(copied)

        self._template_routes = template_routes
        self._templates_populated = True
        return aggregated

    async def read_resource(self, uri: "str") -> "dict[str, Any]":
        """Read a namespaced static or template resource from its owning child server.

        Args:
            uri: Namespaced concrete resource URI.

        Returns:
            Raw `resources/read` result mapping returned by the owning child server.

        Raises:
            MCPClientError: If `uri` does not match any static resource or template route.
        """
        server_name, original_uri = await self._resolve_resource_route(uri)
        return await self._clients[server_name].read_resource(original_uri)

    async def list_prompts(self) -> "list[dict[str, Any]]":
        """Aggregate prompts from all servers with collision-checked `{server}{separator}{prompt}` names.

        Returns:
            List of deep-copied prompt descriptors carrying namespaced `"name"` values.

        Raises:
            ToolNamespaceCollisionError: If `strict_collisions=True` and two prompts share a namespaced name.
        """
        names = list(self._clients.keys())
        per_server = await _gather_children([self._clients[name].list_prompts() for name in names])
        aggregated: list[dict[str, Any]] = []
        routes: dict[str, tuple[str, str]] = {}
        for server_name, items in zip(names, per_server, strict=True):
            for raw_item in items:
                item: Any = raw_item
                if not isinstance(item, Mapping):
                    continue
                original_name = item.get("name")
                if not isinstance(original_name, str) or not original_name:
                    continue
                namespaced_name = f"{server_name}{self._separator}{original_name}"
                if not self._register_route(
                    routes,
                    namespaced_name,
                    server_name,
                    original_name,
                    kind="prompt",
                ):
                    continue
                copied = copy.deepcopy(dict(item))
                copied["name"] = namespaced_name
                aggregated.append(copied)

        self._prompt_routes = routes
        self._prompts_populated = True
        return aggregated

    async def get_prompt(self, name: "str", arguments: "Mapping[str, str] | None" = None) -> "dict[str, Any]":
        """Render a namespaced prompt on its owning child server.

        Args:
            name: Namespaced prompt name (`{server}{separator}{prompt}`).
            arguments: Optional string argument mapping passed to the child server.

        Returns:
            Raw `prompts/get` result mapping returned by the owning child server.

        Raises:
            MCPClientError: If `name` does not resolve to any known child prompt.
        """
        server_name, original_name = await self._resolve_prompt_route(name)
        return await self._clients[server_name].get_prompt(original_name, arguments)

    async def request(self, method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
        """Dispatch a JSON-RPC 2.0 request across the aggregated servers, preserving raw payloads.

        Supports `"tools/list"`, `"tools/call"`, `"resources/list"`, `"resources/templates/list"`,
        `"resources/read"`, `"prompts/list"`, and `"prompts/get"`. Tool calls, resource reads, and
        prompt lookups delegate directly to the owning child's `request()` so raw wire envelopes
        (including `content`, `structuredContent`, `isError`, and `_meta`) remain intact for
        `create_proxy` and `ProxyProvider`.

        Args:
            method: MCP JSON-RPC 2.0 method name.
            params: Optional JSON-RPC parameters dictionary.

        Returns:
            Raw JSON-RPC 2.0 `result` dictionary.

        Raises:
            MCPClientError: If `method` is unsupported, required routing parameters are missing,
                or the target primitive is unknown.
        """
        payload = dict(params) if params is not None else {}
        if method == "tools/list":
            result: dict[str, Any] = {"tools": await self.list_tools()}
        elif method == "tools/call":
            result = await self._request_tool_call(payload)
        elif method == "resources/list":
            result = {"resources": await self.list_resources()}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": await self.list_resource_templates()}
        elif method == "resources/read":
            result = await self._request_resource_read(payload)
        elif method == "prompts/list":
            result = {"prompts": await self.list_prompts()}
        elif method == "prompts/get":
            result = await self._request_prompt_get(payload)
        else:
            msg = f"ClientGroup does not support JSON-RPC method {method!r}"
            raise MCPClientError(msg, code=METHOD_NOT_FOUND)
        return result

    async def _request_tool_call(self, payload: "dict[str, Any]") -> "dict[str, Any]":
        """Forward a raw `tools/call` JSON-RPC request to the owning child server."""
        raw_name = payload.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            msg = "tools/call request requires a non-empty string 'name' parameter"
            raise MCPClientError(msg, code=INVALID_PARAMS)
        server_name, original_name = await self._resolve_tool_route(raw_name)
        child_params = dict(payload)
        child_params["name"] = original_name
        return await self._clients[server_name].request("tools/call", child_params)

    async def _request_resource_read(self, payload: "dict[str, Any]") -> "dict[str, Any]":
        """Forward a raw `resources/read` JSON-RPC request to the owning child server."""
        raw_uri = payload.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri:
            msg = "resources/read request requires a non-empty string 'uri' parameter"
            raise MCPClientError(msg, code=INVALID_PARAMS)
        server_name, original_uri = await self._resolve_resource_route(raw_uri)
        child_params = dict(payload)
        child_params["uri"] = original_uri
        return await self._clients[server_name].request("resources/read", child_params)

    async def _request_prompt_get(self, payload: "dict[str, Any]") -> "dict[str, Any]":
        """Forward a raw `prompts/get` JSON-RPC request to the owning child server."""
        raw_prompt = payload.get("name")
        if not isinstance(raw_prompt, str) or not raw_prompt:
            msg = "prompts/get request requires a non-empty string 'name' parameter"
            raise MCPClientError(msg, code=INVALID_PARAMS)
        server_name, original_prompt = await self._resolve_prompt_route(raw_prompt)
        child_params = dict(payload)
        child_params["name"] = original_prompt
        return await self._clients[server_name].request("prompts/get", child_params)

    def _reset_routes(self) -> "None":
        """Clear cached primitive descriptors and routing tables before re-initialization."""
        self._discovered_tools = []
        self._tool_routes = {}
        self._tools_populated = False
        self._resource_routes = {}
        self._resources_populated = False
        self._template_routes = []
        self._templates_populated = False
        self._prompt_routes = {}
        self._prompts_populated = False

    def _register_route(
        self,
        routes: "dict[str, tuple[str, str]]",
        namespaced_key: "str",
        server_name: "str",
        original_key: "str",
        *,
        kind: "str",
    ) -> "bool":
        """Record a namespaced route or handle collisions according to `strict_collisions`."""
        existing = routes.get(namespaced_key)
        if existing is not None:
            existing_server, existing_original = existing
            if self._strict_collisions:
                msg = (
                    f"ClientGroup {kind} namespace collision for {namespaced_key!r}: "
                    f"({existing_server!r}, {existing_original!r}) conflicts with "
                    f"({server_name!r}, {original_key!r})"
                )
                raise ToolNamespaceCollisionError(msg)
            _logger.warning(
                "ClientGroup %s namespace collision for %r: keeping (%r, %r) and skipping (%r, %r)",
                kind,
                namespaced_key,
                existing_server,
                existing_original,
                server_name,
                original_key,
            )
            return False
        routes[namespaced_key] = (server_name, original_key)
        return True

    async def _resolve_tool_route(self, name: "str") -> "tuple[str, str]":
        """Resolve a namespaced tool name to `(server_name, original_name)`, auto-listing once if needed."""
        route = self._tool_routes.get(name)
        if route is None and not self._tools_populated:
            await self.list_tools()
            route = self._tool_routes.get(name)
        if route is None:
            msg = f"Unknown tool in ClientGroup: {name!r}"
            raise MCPClientError(msg, code=INVALID_PARAMS)
        return route

    async def _resolve_prompt_route(self, name: "str") -> "tuple[str, str]":
        """Resolve a namespaced prompt name to `(server_name, original_name)`, auto-listing once if needed."""
        route = self._prompt_routes.get(name)
        if route is None and not self._prompts_populated:
            await self.list_prompts()
            route = self._prompt_routes.get(name)
        if route is None:
            msg = f"Unknown prompt in ClientGroup: {name!r}"
            raise MCPClientError(msg, code=INVALID_PARAMS)
        return route

    async def _resolve_resource_route(self, uri: "str") -> "tuple[str, str]":
        """Resolve a namespaced concrete URI against static routes first and then URI templates."""
        static_route = self._resource_routes.get(uri)
        if static_route is None and not self._resources_populated:
            await self.list_resources()
            static_route = self._resource_routes.get(uri)
        if static_route is not None:
            return static_route

        if not self._templates_populated:
            await self.list_resource_templates()
        for namespaced_template, server_name, original_template in self._template_routes:
            if _safe_match_uri(namespaced_template, uri):
                original_uri = _unwrap_uri(
                    server_name,
                    uri,
                    had_scheme=_has_uri_scheme(original_template),
                )
                if original_uri is not None:
                    return server_name, original_uri

        msg = f"Unknown resource URI in ClientGroup: {uri!r}"
        raise MCPClientError(msg, code=INVALID_PARAMS)

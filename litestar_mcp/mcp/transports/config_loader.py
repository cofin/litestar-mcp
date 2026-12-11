"""Fail-closed `mcpServers` JSON/dict configuration loader and multi-transport builder."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp._network import OutboundURLPolicy, validate_outbound_url
from litestar_mcp.mcp.routes import MCP_PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS
from litestar_mcp.mcp.transports.group import ClientGroup, _validate_server_name
from litestar_mcp.mcp.transports.legacy_sse import LegacySSEClientTransport
from litestar_mcp.mcp.transports.oauth import OAuthClientProvider
from litestar_mcp.mcp.transports.stdio import (
    StdioClientTransport,
    StdioServerCommandPolicy,
    validate_stdio_command,
)
from litestar_mcp.mcp.transports.streamable_http import StreamableHTTPTransport

if TYPE_CHECKING:
    from collections.abc import Callable

    from litestar_mcp.mcp.transports.base import MCPClientTransport

__all__ = (
    "MCPClientConfigPolicy",
    "MCPClientServerConfig",
    "MCPServersConfig",
    "build_transports_from_config",
    "load_client_group",
    "load_mcp_servers_config",
)

TransportKind = Literal["streamable_http", "stdio", "sse"]

_DEFAULT_STDIO_PROTOCOL_VERSION = "2025-11-25"
_DEFAULT_SSE_PROTOCOL_VERSION = "2025-03-26"
_DEFAULT_MAX_SERVERS = 32
_DEFAULT_MAX_CONFIG_BYTES = 1_048_576
_MIN_PRINTABLE_ASCII = 0x20
_ASCII_DEL = 0x7F
_VALID_TRANSPORTS: frozenset[str] = frozenset({"streamable_http", "stdio", "sse"})
_TRANSPORT_ALIASES: dict[str, TransportKind] = {
    "streamable_http": "streamable_http",
    "streamable-http": "streamable_http",
    "http": "streamable_http",
    "stdio": "stdio",
    "sse": "sse",
}


def _has_control_or_whitespace(value: "str") -> "bool":
    """Return `True` when `value` contains whitespace or ASCII control characters."""
    return any(ch.isspace() or ord(ch) < _MIN_PRINTABLE_ASCII or ord(ch) == _ASCII_DEL for ch in value)


def _validate_positive_int(value: "Any", *, field_name: "str") -> "int":
    """Validate that `value` is a positive non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = f"{field_name} must be a positive integer"
        raise ValueError(msg)
    return value


def _validate_string_sequence(value: "Any", *, field_name: "str", server_name: "str") -> "tuple[str, ...]":
    """Validate a sequence of strings, rejecting bare `str`/`bytes` and control characters."""
    if value is None:
        return ()
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        validated: list[str] = []
        for index, raw_item in enumerate(value):
            item: Any = raw_item
            if isinstance(item, str):
                if "\x00" in item or "\r" in item or "\n" in item:
                    msg = (
                        f"Server {server_name!r} field {field_name!r}[{index}] must not contain NUL or CR/LF characters"
                    )
                    raise ValueError(msg)
                validated.append(item)
                continue
            msg = f"Server {server_name!r} field {field_name!r}[{index}] must be a string, got {type(item).__name__}"
            raise ValueError(msg)
        return tuple(validated)
    msg = f"Server {server_name!r} field {field_name!r} must be a sequence of strings, not {type(value).__name__}"
    raise ValueError(msg)


def _validate_env_mapping(value: "Any", *, server_name: "str") -> "dict[str, str]":
    """Validate an environment variable mapping, rejecting non-strings, NUL bytes, and `=` in keys."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        validated: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            if not isinstance(raw_key, str) or not raw_key or "\x00" in raw_key or "=" in raw_key:
                msg = f"Server {server_name!r} has invalid environment variable name {raw_key!r}"
                raise ValueError(msg)
            if not isinstance(raw_val, str) or "\x00" in raw_val:
                msg = f"Server {server_name!r} environment variable {raw_key!r} must be a string without NUL bytes"
                raise ValueError(msg)
            validated[raw_key] = raw_val
        return validated
    msg = f"Server {server_name!r} field 'env' must be a mapping, got {type(value).__name__}"
    raise ValueError(msg)


def _validate_headers_mapping(value: "Any", *, server_name: "str") -> "dict[str, str]":
    """Validate an HTTP headers mapping, rejecting NUL bytes, CR/LF injection, colons, and whitespace in names."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        validated: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            if not isinstance(raw_key, str) or not raw_key or ":" in raw_key or _has_control_or_whitespace(raw_key):
                msg = f"Server {server_name!r} has invalid HTTP header name {raw_key!r}"
                raise ValueError(msg)
            if not isinstance(raw_val, str) or "\x00" in raw_val or "\r" in raw_val or "\n" in raw_val:
                msg = f"Server {server_name!r} HTTP header {raw_key!r} must be a string without NUL or CR/LF characters"
                raise ValueError(msg)
            validated[raw_key] = raw_val
        return validated
    msg = f"Server {server_name!r} field 'headers' must be a mapping, got {type(value).__name__}"
    raise ValueError(msg)


def _validate_cwd_field(value: "Any", *, server_name: "str") -> "str | None":
    """Validate optional `cwd` working directory string against empty values and NUL/CR/LF bytes."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        msg = f"Server {server_name!r} field 'cwd' must be a non-empty string when provided"
        raise ValueError(msg)
    if "\x00" in value or "\r" in value or "\n" in value:
        msg = f"Server {server_name!r} field 'cwd' must not contain NUL or CR/LF characters"
        raise ValueError(msg)
    return value


def _validate_protocol_version_field(
    value: "Any",
    *,
    transport: "TransportKind",
    server_name: "str",
) -> "str | None":
    """Validate optional MCP `protocol_version` override."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or _has_control_or_whitespace(value):
        msg = f"Server {server_name!r} field 'protocol_version' must be a non-empty string without whitespace"
        raise ValueError(msg)
    if transport == "streamable_http" and value not in SUPPORTED_PROTOCOL_VERSIONS:
        msg = f"Server {server_name!r} has unsupported Streamable HTTP protocol_version {value!r}"
        raise ValueError(msg)
    return value


def _validate_oauth_scopes(value: "Any", *, server_name: "str") -> "tuple[str, ...]":
    """Validate OAuth scope sequence, rejecting bare `str`/`bytes` and empty/whitespace tokens."""
    scopes = _validate_string_sequence(value, field_name="oauth_scopes", server_name=server_name)
    for index, scope in enumerate(scopes):
        if not scope or _has_control_or_whitespace(scope):
            msg = (
                f"Server {server_name!r} field 'oauth_scopes'[{index}] must be a non-empty token "
                "without whitespace or control characters"
            )
            raise ValueError(msg)
    return scopes


class MCPClientServerConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Independent configuration model for one outbound server in an `mcpServers` map."""

    name: str
    """Validated logical server identifier (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`)."""
    transport: Literal["streamable_http", "stdio", "sse"]
    """Selected outbound client transport."""
    url: str | None = None
    """Endpoint URL for `streamable_http` or `sse` transports."""
    command: str | None = None
    """Executable name or path for `stdio` transport."""
    args: tuple[str, ...] = ()
    """Command-line argument tuple for `stdio` transport."""
    env: dict[str, str] = msgspec.field(default_factory=dict)
    """Explicit environment variable overrides for `stdio` transport."""
    headers: dict[str, str] = msgspec.field(default_factory=dict)
    """Static HTTP headers for `streamable_http` or `sse` transports."""
    cwd: str | None = None
    """Optional working directory for `stdio` transport."""
    protocol_version: str | None = None
    """Optional MCP protocol version override (defaults by transport: `2026-07-28` for HTTP, `2025-11-25` for stdio, `2025-03-26` for SSE)."""
    oauth_enabled: bool = False
    """Whether to attach an `OAuthClientProvider` when building HTTP or SSE transports."""
    oauth_scopes: tuple[str, ...] = ()
    """Optional OAuth scopes requested when `oauth_enabled` is `True`."""

    def __post_init__(self) -> "None":
        """Validate server identity, transport compatibility, and field safety invariants."""
        server_name = _validate_server_name(self.name)
        raw_transport: Any = self.transport
        if not isinstance(raw_transport, str) or raw_transport not in _VALID_TRANSPORTS:
            msg = f"Server {server_name!r} has unsupported transport {raw_transport!r}"
            raise ValueError(msg)
        raw_oauth_enabled: Any = self.oauth_enabled
        if not isinstance(raw_oauth_enabled, bool):
            msg = f"Server {server_name!r} field 'oauth_enabled' must be a bool, got {type(raw_oauth_enabled).__name__}"
            raise TypeError(msg)
        _validate_string_sequence(self.args, field_name="args", server_name=server_name)
        _validate_env_mapping(self.env, server_name=server_name)
        _validate_headers_mapping(self.headers, server_name=server_name)
        _validate_cwd_field(self.cwd, server_name=server_name)
        _validate_protocol_version_field(
            self.protocol_version,
            transport=self.transport,
            server_name=server_name,
        )
        _validate_oauth_scopes(self.oauth_scopes, server_name=server_name)
        self._validate_transport_fields(server_name)
        if self.oauth_scopes and not self.oauth_enabled:
            msg = f"Server {server_name!r} cannot specify 'oauth_scopes' when 'oauth_enabled' is False"
            raise ValueError(msg)

    def _validate_transport_fields(self, server_name: "str") -> "None":
        """Enforce required and mutually exclusive fields for the selected `transport`."""
        if self.transport == "stdio":
            if (
                not isinstance(self.command, str)
                or not self.command.strip()
                or "\x00" in self.command
                or "\r" in self.command
                or "\n" in self.command
            ):
                msg = (
                    f"Server {server_name!r} with 'stdio' transport requires a non-empty 'command' "
                    "without NUL or CR/LF characters"
                )
                raise ValueError(msg)
            if self.url is not None:
                msg = f"Server {server_name!r} with 'stdio' transport cannot specify 'url'"
                raise ValueError(msg)
            if self.headers:
                msg = f"Server {server_name!r} with 'stdio' transport cannot specify HTTP 'headers'"
                raise ValueError(msg)
            if self.oauth_enabled or self.oauth_scopes:
                msg = f"Server {server_name!r} with 'stdio' transport does not support OAuth"
                raise ValueError(msg)
            return

        if (
            not isinstance(self.url, str)
            or not self.url.strip()
            or "\x00" in self.url
            or "\r" in self.url
            or "\n" in self.url
        ):
            msg = (
                f"Server {server_name!r} with {self.transport!r} transport requires a non-empty 'url' "
                "without NUL or CR/LF characters"
            )
            raise ValueError(msg)
        if self.command is not None:
            msg = f"Server {server_name!r} with {self.transport!r} transport cannot specify 'command'"
            raise ValueError(msg)
        if self.args or self.cwd is not None or self.env:
            msg = f"Server {server_name!r} with {self.transport!r} transport cannot specify 'args', 'cwd', or 'env'"
            raise ValueError(msg)


class MCPClientConfigPolicy(msgspec.Struct, frozen=True, kw_only=True):
    """Fail-closed security policy governing `mcpServers` loading and transport instantiation."""

    allow_http: bool = False
    """Allow `streamable_http` server entries."""
    allow_sse: bool = False
    """Allow legacy `sse` server entries."""
    allow_stdio: bool = False
    """Allow local subprocess `stdio` server entries."""
    url_policy: OutboundURLPolicy = msgspec.field(default_factory=OutboundURLPolicy)
    """SSRF and host allowlist policy enforced on HTTP and SSE URLs."""
    stdio_policy: StdioServerCommandPolicy = msgspec.field(default_factory=StdioServerCommandPolicy)
    """Command allowlist and frame-size policy enforced on stdio entries."""
    max_servers: int = _DEFAULT_MAX_SERVERS
    """Maximum number of server entries permitted in one config."""
    max_config_bytes: int = _DEFAULT_MAX_CONFIG_BYTES
    """Maximum byte length accepted when loading raw JSON strings, bytes, or files."""

    def __post_init__(self) -> "None":
        """Validate boolean toggles, nested sub-policy types, and positive size caps."""
        for flag_name, flag_val in (
            ("allow_http", self.allow_http),
            ("allow_sse", self.allow_sse),
            ("allow_stdio", self.allow_stdio),
        ):
            raw_flag: Any = flag_val
            if not isinstance(raw_flag, bool):
                msg = f"{flag_name} must be a bool, got {type(raw_flag).__name__}"
                raise TypeError(msg)
        raw_url_policy: Any = self.url_policy
        if not isinstance(raw_url_policy, OutboundURLPolicy):
            msg = f"url_policy must be an OutboundURLPolicy instance, got {type(raw_url_policy).__name__}"
            raise TypeError(msg)
        raw_stdio_policy: Any = self.stdio_policy
        if not isinstance(raw_stdio_policy, StdioServerCommandPolicy):
            msg = f"stdio_policy must be a StdioServerCommandPolicy instance, got {type(raw_stdio_policy).__name__}"
            raise TypeError(msg)
        _validate_positive_int(self.max_servers, field_name="max_servers")
        _validate_positive_int(self.max_config_bytes, field_name="max_config_bytes")


class MCPServersConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Validated collection of outbound MCP client server configs."""

    servers: dict[str, MCPClientServerConfig]
    """Mapping from logical server name to validated `MCPClientServerConfig`."""

    def __post_init__(self) -> "None":
        """Validate server mapping keys and confirm each key matches `server.name`."""
        raw_servers: Any = self.servers
        if not isinstance(raw_servers, Mapping):
            msg = f"servers must be a mapping, got {type(raw_servers).__name__}"
            raise TypeError(msg)
        for key, server in self.servers.items():
            validated_key = _validate_server_name(key)
            raw_server: Any = server
            if not isinstance(raw_server, MCPClientServerConfig):
                msg = (
                    f"Server entry {validated_key!r} must be an MCPClientServerConfig, got {type(raw_server).__name__}"
                )
                raise TypeError(msg)
            if server.name != validated_key:
                msg = f"Server map key {validated_key!r} does not match config name {server.name!r}"
                raise ValueError(msg)


def _resolve_policy(policy: "MCPClientConfigPolicy | None") -> "MCPClientConfigPolicy":
    """Validate optional `policy` and default to fail-closed `MCPClientConfigPolicy()`."""
    raw_policy: Any = policy
    if raw_policy is not None and not isinstance(raw_policy, MCPClientConfigPolicy):
        msg = f"policy must be an MCPClientConfigPolicy instance, got {type(raw_policy).__name__}"
        raise TypeError(msg)
    return policy if policy is not None else MCPClientConfigPolicy()


def _decode_bounded_json(raw_bytes: "bytes", *, max_config_bytes: "int") -> "Mapping[str, Any]":
    """Enforce `max_config_bytes` before JSON decoding and verify the root is a mapping."""
    if len(raw_bytes) > max_config_bytes:
        msg = f"MCP servers config payload ({len(raw_bytes)} bytes) exceeds max_config_bytes ({max_config_bytes})"
        raise ValueError(msg)
    try:
        decoded = decode_json(raw_bytes)
    except (SerializationException, msgspec.MsgspecError, ValueError, TypeError) as exc:
        msg = f"Malformed JSON in MCP servers config: {exc}"
        raise ValueError(msg) from exc
    if isinstance(decoded, Mapping):
        return decoded
    msg = "MCP servers config root must be a JSON object"
    raise ValueError(msg)


def _load_raw_config_mapping(
    source: "Mapping[str, Any] | str | bytes | Path",
    *,
    max_config_bytes: "int",
) -> "Mapping[str, Any]":
    """Load an `mcpServers` root mapping from a dict, JSON string/bytes, or local `Path`."""
    raw_source: Any = source
    if isinstance(raw_source, Mapping):
        return raw_source
    if isinstance(raw_source, Path):
        file_size = raw_source.stat().st_size
        if file_size > max_config_bytes:
            msg = (
                f"MCP servers config file {str(raw_source)!r} ({file_size} bytes) "
                f"exceeds max_config_bytes ({max_config_bytes})"
            )
            raise ValueError(msg)
        with raw_source.open("rb") as fh:
            raw_bytes = fh.read(max_config_bytes + 1)
        return _decode_bounded_json(raw_bytes, max_config_bytes=max_config_bytes)
    if isinstance(raw_source, bytes):
        return _decode_bounded_json(raw_source, max_config_bytes=max_config_bytes)
    if isinstance(raw_source, str):
        return _decode_bounded_json(raw_source.encode("utf-8"), max_config_bytes=max_config_bytes)
    msg = f"source must be a Mapping, JSON str, bytes, or Path, got {type(raw_source).__name__}"
    raise TypeError(msg)


def _normalize_transport_label(raw_value: "Any", *, field_name: "str", server_name: "str") -> "TransportKind":
    """Normalize an explicit `type` or `transport` label into a canonical `TransportKind`."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        msg = f"Server {server_name!r} field {field_name!r} must be a non-empty string"
        raise ValueError(msg)
    normalized = _TRANSPORT_ALIASES.get(raw_value.strip().lower())
    if normalized is None:
        msg = f"Server {server_name!r} has unsupported {field_name!r} value {raw_value!r}"
        raise ValueError(msg)
    return normalized


def _infer_server_transport(server_name: "str", entry: "Mapping[str, Any]") -> "TransportKind":
    """Determine server transport from explicit `type`/`transport` or `command`/`url`, rejecting conflicts."""
    raw_type = entry.get("type")
    raw_transport = entry.get("transport")
    explicit_type = (
        _normalize_transport_label(raw_type, field_name="type", server_name=server_name)
        if raw_type is not None
        else None
    )
    explicit_transport = (
        _normalize_transport_label(raw_transport, field_name="transport", server_name=server_name)
        if raw_transport is not None
        else None
    )
    if explicit_type is not None and explicit_transport is not None and explicit_type != explicit_transport:
        msg = (
            f"Server {server_name!r} has conflicting 'type' ({explicit_type!r}) "
            f"and 'transport' ({explicit_transport!r}) fields"
        )
        raise ValueError(msg)
    explicit = explicit_type if explicit_type is not None else explicit_transport

    has_url = entry.get("url") is not None
    has_command = entry.get("command") is not None
    if has_url and has_command:
        msg = f"Server {server_name!r} cannot specify both 'url' and 'command'"
        raise ValueError(msg)

    if explicit is not None:
        return explicit
    if has_command:
        return "stdio"
    if has_url:
        return "streamable_http"
    msg = f"Server {server_name!r} must specify 'url', 'command', or an explicit 'type'/'transport'"
    raise ValueError(msg)


def _check_transport_allowed(server_name: "str", transport: "TransportKind", policy: "MCPClientConfigPolicy") -> "None":
    """Verify `policy` permits `transport`, raising `ValueError` under fail-closed defaults."""
    if transport == "streamable_http" and not policy.allow_http:
        msg = f"Server {server_name!r} uses 'streamable_http' transport, which is disallowed by policy"
        raise ValueError(msg)
    if transport == "sse" and not policy.allow_sse:
        msg = f"Server {server_name!r} uses 'sse' transport, which is disallowed by policy"
        raise ValueError(msg)
    if transport == "stdio" and not policy.allow_stdio:
        msg = f"Server {server_name!r} uses 'stdio' transport, which is disallowed by policy"
        raise ValueError(msg)


def _parse_protocol_version_entry(
    server_name: "str",
    entry: "Mapping[str, Any]",
    *,
    transport: "TransportKind",
) -> "str | None":
    """Parse optional `protocol_version` / `protocolVersion`, rejecting conflicting duplicates."""
    snake = entry.get("protocol_version")
    camel = entry.get("protocolVersion")
    if snake is not None and camel is not None and snake != camel:
        msg = f"Server {server_name!r} has conflicting 'protocol_version' and 'protocolVersion' fields"
        raise ValueError(msg)
    chosen = snake if snake is not None else camel
    return _validate_protocol_version_field(chosen, transport=transport, server_name=server_name)


def _parse_nested_oauth(server_name: "str", raw_oauth: "Any") -> "tuple[bool | None, tuple[str, ...] | None]":
    """Parse an optional nested `oauth` boolean or mapping block."""
    if raw_oauth is None:
        return None, None
    if isinstance(raw_oauth, bool):
        return raw_oauth, None
    if isinstance(raw_oauth, Mapping):
        raw_nested_enabled = raw_oauth.get("enabled", True)
        if isinstance(raw_nested_enabled, bool):
            nested_scopes = (
                _validate_oauth_scopes(raw_oauth["scopes"], server_name=server_name)
                if "scopes" in raw_oauth and raw_oauth["scopes"] is not None
                else None
            )
            return raw_nested_enabled, nested_scopes
        msg = f"Server {server_name!r} field 'oauth.enabled' must be a bool"
        raise ValueError(msg)
    msg = f"Server {server_name!r} field 'oauth' must be a bool or mapping, got {type(raw_oauth).__name__}"
    raise ValueError(msg)


def _parse_oauth_entry(server_name: "str", entry: "Mapping[str, Any]") -> "tuple[bool, tuple[str, ...]]":
    """Parse flat `oauth_enabled`/`oauth_scopes` or nested `oauth` config, rejecting conflicts."""
    enabled_snake = entry.get("oauth_enabled")
    enabled_camel = entry.get("oauthEnabled")
    if enabled_snake is not None and not isinstance(enabled_snake, bool):
        msg = f"Server {server_name!r} field 'oauth_enabled' must be a bool"
        raise ValueError(msg)
    if enabled_camel is not None and not isinstance(enabled_camel, bool):
        msg = f"Server {server_name!r} field 'oauthEnabled' must be a bool"
        raise ValueError(msg)
    if enabled_snake is not None and enabled_camel is not None and enabled_snake != enabled_camel:
        msg = f"Server {server_name!r} has conflicting 'oauth_enabled' and 'oauthEnabled' fields"
        raise ValueError(msg)
    flat_enabled = enabled_snake if enabled_snake is not None else enabled_camel

    scopes_snake = entry.get("oauth_scopes")
    scopes_camel = entry.get("oauthScopes")
    parsed_snake = _validate_oauth_scopes(scopes_snake, server_name=server_name) if scopes_snake is not None else None
    parsed_camel = _validate_oauth_scopes(scopes_camel, server_name=server_name) if scopes_camel is not None else None
    if parsed_snake is not None and parsed_camel is not None and parsed_snake != parsed_camel:
        msg = f"Server {server_name!r} has conflicting 'oauth_scopes' and 'oauthScopes' fields"
        raise ValueError(msg)
    flat_scopes = parsed_snake if parsed_snake is not None else parsed_camel

    nested_enabled, nested_scopes = _parse_nested_oauth(server_name, entry.get("oauth"))

    if flat_enabled is not None and nested_enabled is not None and flat_enabled != nested_enabled:
        msg = f"Server {server_name!r} has conflicting 'oauth' and 'oauth_enabled' values"
        raise ValueError(msg)
    if flat_scopes is not None and nested_scopes is not None and flat_scopes != nested_scopes:
        msg = f"Server {server_name!r} has conflicting 'oauth.scopes' and 'oauth_scopes' values"
        raise ValueError(msg)

    resolved_enabled = (
        flat_enabled if flat_enabled is not None else (nested_enabled if nested_enabled is not None else False)
    )
    resolved_scopes = flat_scopes if flat_scopes is not None else (nested_scopes if nested_scopes is not None else ())
    return resolved_enabled, resolved_scopes


def _parse_server_entry(
    raw_name: "Any",
    raw_entry: "Any",
    *,
    policy: "MCPClientConfigPolicy",
) -> "MCPClientServerConfig":
    """Parse and policy-validate a single entry under `mcpServers`."""
    server_name = _validate_server_name(raw_name)
    if raw_entry is None or not isinstance(raw_entry, Mapping):
        msg = f"Server {server_name!r} entry must be a JSON object, got {type(raw_entry).__name__}"
        raise ValueError(msg)

    transport = _infer_server_transport(server_name, raw_entry)
    _check_transport_allowed(server_name, transport, policy)

    raw_url = raw_entry.get("url")
    raw_command = raw_entry.get("command")
    args_tuple = _validate_string_sequence(raw_entry.get("args"), field_name="args", server_name=server_name)
    env_map = _validate_env_mapping(raw_entry.get("env"), server_name=server_name)
    headers_map = _validate_headers_mapping(raw_entry.get("headers"), server_name=server_name)
    cwd_val = _validate_cwd_field(raw_entry.get("cwd"), server_name=server_name)
    protocol_version = _parse_protocol_version_entry(server_name, raw_entry, transport=transport)
    oauth_enabled, oauth_scopes = _parse_oauth_entry(server_name, raw_entry)

    url_val: str | None = None
    command_val: str | None = None
    if transport == "stdio":
        if not isinstance(raw_command, str) or not raw_command.strip():
            msg = f"Server {server_name!r} with 'stdio' transport requires a non-empty string 'command'"
            raise ValueError(msg)
        if raw_url is not None or headers_map or oauth_enabled or oauth_scopes:
            msg = f"Server {server_name!r} with 'stdio' transport cannot specify 'url', 'headers', or OAuth options"
            raise ValueError(msg)
        command_val, args_tuple = validate_stdio_command(raw_command, args_tuple, policy=policy.stdio_policy)
    else:
        if not isinstance(raw_url, str) or not raw_url.strip():
            msg = f"Server {server_name!r} with {transport!r} transport requires a non-empty string 'url'"
            raise ValueError(msg)
        if raw_command is not None or args_tuple or cwd_val is not None or env_map:
            msg = (
                f"Server {server_name!r} with {transport!r} transport cannot specify 'command', 'args', 'cwd', or 'env'"
            )
            raise ValueError(msg)
        url_val = validate_outbound_url(raw_url, policy=policy.url_policy)

    return MCPClientServerConfig(
        name=server_name,
        transport=transport,
        url=url_val,
        command=command_val,
        args=args_tuple,
        env=env_map,
        headers=headers_map,
        cwd=cwd_val,
        protocol_version=protocol_version,
        oauth_enabled=oauth_enabled,
        oauth_scopes=oauth_scopes,
    )


def load_mcp_servers_config(
    source: "Mapping[str, Any] | str | bytes | Path",
    *,
    policy: "MCPClientConfigPolicy | None" = None,
) -> "MCPServersConfig":
    """Load and validate an `mcpServers` configuration against a fail-closed `MCPClientConfigPolicy`.

    Default `MCPClientConfigPolicy()` denies all transports (`allow_http=False`, `allow_sse=False`,
    `allow_stdio=False`), enforces `max_config_bytes` prior to JSON decoding (including checking
    `path.stat().st_size` first for `Path` sources), caps server count at `max_servers`, and
    validates URLs via `OutboundURLPolicy` and stdio commands via `StdioServerCommandPolicy`.

    Args:
        source: Raw mapping, JSON string, UTF-8 JSON bytes, or local filesystem `Path`.
        policy: Optional `MCPClientConfigPolicy`; defaults to fail-closed `MCPClientConfigPolicy()`.

    Returns:
        Validated immutable `MCPServersConfig`.

    Raises:
        TypeError: If `source` or `policy` has an unsupported type.
        URLPolicyError: If an HTTP or SSE server URL violates `policy.url_policy`.
        ValueError: If the payload exceeds size or server caps, is malformed JSON, lacks an
            `"mcpServers"` object, selects a disallowed transport, or fails field validation.
    """
    effective_policy = _resolve_policy(policy)
    root = _load_raw_config_mapping(source, max_config_bytes=effective_policy.max_config_bytes)
    raw_servers = root.get("mcpServers")
    if "mcpServers" not in root or not isinstance(raw_servers, Mapping):
        msg = "MCP servers config must contain a top-level 'mcpServers' object"
        raise ValueError(msg)
    if len(raw_servers) > effective_policy.max_servers:
        msg = (
            f"MCP servers config defines {len(raw_servers)} servers, "
            f"exceeding policy.max_servers ({effective_policy.max_servers})"
        )
        raise ValueError(msg)

    parsed_servers: dict[str, MCPClientServerConfig] = {}
    for raw_name, raw_entry in raw_servers.items():
        server_config = _parse_server_entry(raw_name, raw_entry, policy=effective_policy)
        parsed_servers[server_config.name] = server_config

    return MCPServersConfig(servers=parsed_servers)


def _build_transports_and_auths(
    config: "MCPServersConfig",
    *,
    policy: "MCPClientConfigPolicy | None" = None,
    oauth_factory: "Callable[[MCPClientServerConfig], OAuthClientProvider] | None" = None,
) -> "tuple[dict[str, MCPClientTransport], list[OAuthClientProvider]]":
    """Build outbound transports and track factory-created `OAuthClientProvider` instances."""
    raw_config: Any = config
    if not isinstance(raw_config, MCPServersConfig):
        msg = f"config must be an MCPServersConfig instance, got {type(raw_config).__name__}"
        raise TypeError(msg)
    effective_policy = _resolve_policy(policy)
    raw_oauth_factory: Any = oauth_factory
    if raw_oauth_factory is not None and not callable(raw_oauth_factory):
        msg = f"oauth_factory must be callable when provided, got {type(raw_oauth_factory).__name__}"
        raise TypeError(msg)
    if len(config.servers) > effective_policy.max_servers:
        msg = (
            f"MCPServersConfig defines {len(config.servers)} servers, "
            f"exceeding policy.max_servers ({effective_policy.max_servers})"
        )
        raise ValueError(msg)

    transports: dict[str, MCPClientTransport] = {}
    owned_auths: list[OAuthClientProvider] = []
    for server_name, server in config.servers.items():
        _check_transport_allowed(server_name, server.transport, effective_policy)
        if server.transport == "stdio":
            if server.command is None:
                msg = f"Server {server_name!r} with 'stdio' transport requires 'command'"
                raise ValueError(msg)
            stdio_version = (
                server.protocol_version if server.protocol_version is not None else _DEFAULT_STDIO_PROTOCOL_VERSION
            )
            transports[server_name] = StdioClientTransport(
                server.command,
                server.args,
                env=server.env or None,
                cwd=server.cwd,
                policy=effective_policy.stdio_policy,
                protocol_version=stdio_version,
            )
            continue

        if server.url is None:
            msg = f"Server {server_name!r} with {server.transport!r} transport requires 'url'"
            raise ValueError(msg)
        auth: OAuthClientProvider | None = None
        if server.oauth_enabled:
            if oauth_factory is None:
                msg = (
                    f"Server {server_name!r} sets oauth_enabled=True, which requires an explicit oauth_factory "
                    "to build OAuthClientProvider instances"
                )
                raise ValueError(msg)
            candidate_auth: Any = oauth_factory(server)
            if not isinstance(candidate_auth, OAuthClientProvider):
                msg = (
                    f"oauth_factory for server {server_name!r} must return an OAuthClientProvider, "
                    f"got {type(candidate_auth).__name__}"
                )
                raise TypeError(msg)
            auth = candidate_auth
            owned_auths.append(candidate_auth)

        if server.transport == "streamable_http":
            http_version = server.protocol_version if server.protocol_version is not None else MCP_PROTOCOL_VERSION
            transports[server_name] = StreamableHTTPTransport(
                server.url,
                headers=server.headers or None,
                auth=auth,
                url_policy=effective_policy.url_policy,
                protocol_version=http_version,
            )
        else:
            sse_version = (
                server.protocol_version if server.protocol_version is not None else _DEFAULT_SSE_PROTOCOL_VERSION
            )
            transports[server_name] = LegacySSEClientTransport(
                server.url,
                headers=server.headers or None,
                auth=auth,
                url_policy=effective_policy.url_policy,
                protocol_version=sse_version,
            )
    return transports, owned_auths


def build_transports_from_config(
    config: "MCPServersConfig",
    *,
    policy: "MCPClientConfigPolicy | None" = None,
    oauth_factory: "Callable[[MCPClientServerConfig], OAuthClientProvider] | None" = None,
) -> "dict[str, MCPClientTransport]":
    """Instantiate concrete `MCPClientTransport` clients from a validated `MCPServersConfig`.

    Enforces `policy` transport permissions, server count limits, `url_policy` on HTTP and SSE
    transports, and `stdio_policy` on stdio transports. Applies transport-specific default
    protocol versions (`"2026-07-28"` for Streamable HTTP, `"2025-11-25"` for stdio, and
    `"2025-03-26"` for legacy SSE) when `server.protocol_version` is `None`.

    Args:
        config: Validated `MCPServersConfig`.
        policy: Optional `MCPClientConfigPolicy`; defaults to fail-closed `MCPClientConfigPolicy()`.
        oauth_factory: Optional callable returning an `OAuthClientProvider` for servers with
            `oauth_enabled=True`. Required whenever any configured server enables OAuth.

    Returns:
        Dictionary mapping logical server names to concrete `MCPClientTransport` instances.

    Raises:
        TypeError: If `config`, `policy`, `oauth_factory`, or an `oauth_factory` return value
            has an invalid type.
        URLPolicyError: If an HTTP or SSE server URL violates `policy.url_policy`.
        ValueError: If any server transport is disallowed by `policy`, server count exceeds
            `policy.max_servers`, or a server enables OAuth without `oauth_factory`.
    """
    transports, _ = _build_transports_and_auths(config, policy=policy, oauth_factory=oauth_factory)
    return transports


def load_client_group(
    source: "Mapping[str, Any] | str | bytes | Path",
    *,
    policy: "MCPClientConfigPolicy | None" = None,
    oauth_factory: "Callable[[MCPClientServerConfig], OAuthClientProvider] | None" = None,
    separator: "str" = "_",
    strict_collisions: "bool" = True,
) -> "ClientGroup":
    """Load an `mcpServers` config, build its outbound transports, and return a `ClientGroup`.

    Args:
        source: Raw mapping, JSON string, UTF-8 JSON bytes, or local filesystem `Path`.
        policy: Optional `MCPClientConfigPolicy`; defaults to fail-closed `MCPClientConfigPolicy()`.
        oauth_factory: Optional callable returning an `OAuthClientProvider` for OAuth-enabled servers.
        separator: Non-empty whitespace-free string separating server names from tool/prompt names.
        strict_collisions: Raise `ToolNamespaceCollisionError` on collisions when `True`.

    Returns:
        Configured `ClientGroup` wrapping all built `MCPClientTransport` instances.
    """
    config = load_mcp_servers_config(source, policy=policy)
    transports, owned_auths = _build_transports_and_auths(config, policy=policy, oauth_factory=oauth_factory)
    return ClientGroup(
        transports,
        separator=separator,
        strict_collisions=strict_collisions,
        _owned_closeables=owned_auths,
    )

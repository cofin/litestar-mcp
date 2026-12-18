"""Atomic JSON and TOML MCP host configuration installer (`litestar mcp install`)."""

import contextlib
import importlib
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import msgspec

from litestar_mcp.core.serialization import decode_json, format_json

if TYPE_CHECKING:
    from collections.abc import Mapping

    import click
else:
    try:
        import rich_click as click
    except ImportError:
        import click

__all__ = (
    "HOST_TARGETS",
    "HostTargetName",
    "HostTargetSpec",
    "InstallPlan",
    "InstallResult",
    "apply_host_install",
    "install_command",
    "plan_host_install",
    "resolve_host_config_path",
)

HostTargetName = Literal["claude-code", "claude-desktop", "cursor", "gemini-cli", "antigravity"]

_DEFAULT_BASE_URL = "http://127.0.0.1:8000"
_ENV_VAR_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOML_BARE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
_TOML_KEY_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_FORBIDDEN_CONTROL_CHARS = ("\x00", "\n", "\r")
_ASCII_CONTROL_LIMIT = 0x20
_ASCII_DEL = 0x7F
_MIN_SERVER_TABLE_DEPTH = 2
_PROJECT_PATH_PARTS: dict[HostTargetName, tuple[str, ...]] = {
    "claude-code": (".mcp.json",),
    "cursor": (".cursor", "mcp.json"),
    "gemini-cli": (".gemini", "settings.json"),
}
_USER_STATIC_PATH_PARTS: dict[HostTargetName, tuple[str, ...]] = {
    "claude-code": (".claude.json",),
    "cursor": (".cursor", "mcp.json"),
    "gemini-cli": (".gemini", "settings.json"),
    "antigravity": (".gemini", "antigravity", "mcp_config.json"),
}


class HostTargetSpec(msgspec.Struct, frozen=True, kw_only=True):
    """Metadata describing an MCP host client configuration format and transport capabilities."""

    name: HostTargetName
    """Canonical host target identifier."""
    display_name: str
    """Human-readable host client name."""
    default_format: Literal["json", "toml"] = "json"
    """Default configuration serialization format for this host."""
    servers_key: str = "mcpServers"
    """Top-level mapping key holding registered MCP servers."""
    supports_http: bool = True
    """Whether the host natively supports direct HTTP MCP server entries."""
    http_url_key: str = "url"
    """Entry field name used to store the HTTP endpoint URL."""
    http_type_value: str | None = "http"
    """Optional `type` field emitted on HTTP server entries, or `None` when omitted."""
    supports_project_scope: bool = False
    """Whether the host supports project-local configuration files."""


HOST_TARGETS: dict[HostTargetName, HostTargetSpec] = {
    "claude-code": HostTargetSpec(
        name="claude-code",
        display_name="Claude Code",
        default_format="json",
        servers_key="mcpServers",
        supports_http=True,
        http_url_key="url",
        http_type_value="http",
        supports_project_scope=True,
    ),
    "claude-desktop": HostTargetSpec(
        name="claude-desktop",
        display_name="Claude Desktop",
        default_format="json",
        servers_key="mcpServers",
        supports_http=False,
        http_url_key="url",
        http_type_value="http",
        supports_project_scope=False,
    ),
    "cursor": HostTargetSpec(
        name="cursor",
        display_name="Cursor",
        default_format="json",
        servers_key="mcpServers",
        supports_http=True,
        http_url_key="url",
        http_type_value="http",
        supports_project_scope=True,
    ),
    "gemini-cli": HostTargetSpec(
        name="gemini-cli",
        display_name="Gemini CLI",
        default_format="json",
        servers_key="mcpServers",
        supports_http=True,
        http_url_key="httpUrl",
        http_type_value=None,
        supports_project_scope=True,
    ),
    "antigravity": HostTargetSpec(
        name="antigravity",
        display_name="Antigravity",
        default_format="json",
        servers_key="mcpServers",
        supports_http=True,
        http_url_key="serverUrl",
        http_type_value=None,
        supports_project_scope=False,
    ),
}


class InstallPlan(msgspec.Struct, frozen=True, kw_only=True):
    """Validated host configuration mutation plan produced prior to disk writes."""

    target: HostTargetName
    """Canonical host target identifier."""
    server_name: str
    """Registered server key written into the host configuration."""
    mode: Literal["stdio", "bridge", "http"]
    """Transport mode configured for the server entry."""
    config_path: str
    """Resolved filesystem path to the target configuration file."""
    config_format: Literal["json", "toml"]
    """Resolved file format (`"json"` or `"toml"`)."""
    entry: dict[str, Any]
    """Generated MCP server entry payload."""
    rendered_content: str
    """Full configuration file content after merging the server entry."""
    existed: bool
    """Whether the target configuration file already existed on disk when planned."""
    changed: bool
    """Whether applying the plan alters the file contents on disk."""


class InstallResult(msgspec.Struct, frozen=True, kw_only=True):
    """Outcome summary returned after applying or previewing an `InstallPlan`."""

    target: HostTargetName
    """Canonical host target identifier."""
    server_name: str
    """Registered server key."""
    config_path: str
    """Resolved filesystem path to the target configuration file."""
    status: Literal["dry-run", "created", "updated", "unchanged"]
    """Outcome status of the install operation."""
    backup_path: str | None = None
    """Path to the `.bak` backup file when an existing file was overwritten."""


def _validate_no_control_chars(value: "str", *, label: "str") -> "None":
    if any(ch in value for ch in _FORBIDDEN_CONTROL_CHARS):
        msg = f"{label} must not contain newline or NUL characters."
        raise ValueError(msg)


def _join_base_url_and_path(base_url: "str", path: "str") -> "str":
    base = base_url.rstrip("/")
    route_path = path.strip("/")
    return f"{base}/{route_path}" if route_path else base


def _validate_http_url(url: "str", *, label: "str") -> "str":
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        msg = f"Invalid {label} {url!r}; expected an http:// or https:// URL with a host."
        raise ValueError(msg)
    return url


def _resolve_http_url(*, endpoint: "str | None", base_url: "str | None", base_path: "str") -> "str":
    _validate_no_control_chars(base_path, label="base_path")
    if endpoint is not None:
        cleaned_endpoint = endpoint.strip()
        if not cleaned_endpoint:
            msg = "--endpoint cannot be empty."
            raise ValueError(msg)
        _validate_no_control_chars(cleaned_endpoint, label="endpoint")
        return _validate_http_url(cleaned_endpoint, label="endpoint")
    if base_url is not None:
        cleaned_base_url = base_url.strip()
        if not cleaned_base_url:
            msg = "--base-url cannot be empty."
            raise ValueError(msg)
        _validate_no_control_chars(cleaned_base_url, label="base_url")
        validated_base_url = _validate_http_url(cleaned_base_url, label="base_url")
        return _join_base_url_and_path(validated_base_url, base_path)
    return _join_base_url_and_path(_DEFAULT_BASE_URL, base_path)


def _validate_headers(headers: "Mapping[Any, Any] | None") -> "dict[str, str]":
    if not headers:
        return {}
    validated: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            msg = "Header keys and values must be strings."
            raise TypeError(msg)
        _validate_no_control_chars(raw_key, label="Header name")
        _validate_no_control_chars(raw_value, label="Header value")
        cleaned_key = raw_key.strip()
        if not cleaned_key or ":" in cleaned_key:
            msg = f"Invalid header name {raw_key!r}."
            raise ValueError(msg)
        validated[cleaned_key] = raw_value.strip()
    return validated


def _validate_env_vars(env_vars: "Mapping[Any, Any] | None") -> "dict[str, str]":
    if not env_vars:
        return {}
    validated: dict[str, str] = {}
    for raw_key, raw_value in env_vars.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            msg = "Environment variable keys and values must be strings."
            raise TypeError(msg)
        _validate_no_control_chars(raw_key, label="Environment variable name")
        _validate_no_control_chars(raw_value, label="Environment variable value")
        cleaned_key = raw_key.strip()
        if not cleaned_key or "=" in cleaned_key:
            msg = f"Invalid environment variable name {raw_key!r}."
            raise ValueError(msg)
        validated[cleaned_key] = raw_value
    return validated


def _build_runner_command(
    runner: "str",
    app_path: "str | None",
) -> "tuple[str, list[str]]":
    app_args = ["--app", app_path] if app_path is not None else []
    if runner == "litestar":
        return "litestar", app_args
    if runner == "uv":
        return "uv", ["run", "litestar", *app_args]
    if runner == "python":
        return sys.executable, ["-m", "litestar", *app_args]
    msg = f"Unsupported runner {runner!r}; expected 'litestar', 'uv', or 'python'."
    raise ValueError(msg)


def _build_entry(
    *,
    spec: "HostTargetSpec",
    mode: "Literal['stdio', 'bridge', 'http']",
    runner: "Literal['litestar', 'uv', 'python']",
    app_path: "str | None",
    base_path: "str",
    endpoint: "str | None",
    base_url: "str | None",
    bearer_env: "str | None",
    headers: "dict[str, str]",
    env_vars: "dict[str, str]",
    force: "bool",
) -> "dict[str, Any]":
    if mode not in {"stdio", "bridge", "http"}:
        msg = f"Unsupported transport mode {mode!r}; expected 'stdio', 'bridge', or 'http'."  # type: ignore[unreachable]
        raise ValueError(msg)

    if mode == "http":
        if not spec.supports_http and not force:
            msg = (
                f"Host target {spec.name!r} ({spec.display_name}) does not support direct HTTP MCP servers. "
                "Use --mode bridge (or pass --force to override)."
            )
            raise ValueError(msg)
        if bearer_env is not None:
            msg = "--bearer-env is only supported for 'stdio' and 'bridge' modes; use --mode bridge or pass --header."
            raise ValueError(msg)
        if env_vars:
            msg = "--env is only supported for 'stdio' and 'bridge' modes."
            raise ValueError(msg)
        resolved_url = _resolve_http_url(endpoint=endpoint, base_url=base_url, base_path=base_path)
        entry: dict[str, Any] = {}
        if spec.http_type_value is not None:
            entry["type"] = spec.http_type_value
        entry[spec.http_url_key] = resolved_url
        if headers:
            entry["headers"] = dict(headers)
        return entry

    command, args = _build_runner_command(runner, app_path)
    if mode == "stdio":
        args.extend(["mcp", "stdio"])
    else:
        resolved_url = _resolve_http_url(endpoint=endpoint, base_url=base_url, base_path=base_path)
        args.extend(["mcp", "bridge", "--endpoint", resolved_url])

    if bearer_env is not None:
        args.extend(["--bearer-env", bearer_env])
    for header_name, header_value in headers.items():
        args.extend(["--header", f"{header_name}: {header_value}"])

    entry = {"command": command, "args": args}
    if env_vars:
        entry["env"] = dict(env_vars)
    return entry


def _load_toml_module() -> "Any | None":
    try:
        return importlib.import_module("tomllib")
    except ImportError:
        try:
            return importlib.import_module("tomli")
        except ImportError:
            return None


def _toml_format_string(value: "str") -> "str":
    escaped: list[str] = ['"']
    for ch in value:
        if ch == "\\":
            escaped.append("\\\\")
        elif ch == '"':
            escaped.append('\\"')
        elif ch == "\b":
            escaped.append("\\b")
        elif ch == "\f":
            escaped.append("\\f")
        elif ch == "\n":
            escaped.append("\\n")
        elif ch == "\r":
            escaped.append("\\r")
        elif ch == "\t":
            escaped.append("\\t")
        elif ord(ch) < _ASCII_CONTROL_LIMIT or ord(ch) == _ASCII_DEL:
            escaped.append(f"\\u{ord(ch):04x}")
        else:
            escaped.append(ch)
    escaped.append('"')
    return "".join(escaped)


def _toml_format_key(key: "str") -> "str":
    if _TOML_BARE_KEY_PATTERN.match(key):
        return key
    return _toml_format_string(key)


def _toml_format_value(value: "Any") -> "str":
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_format_string(value)
    if isinstance(value, (list, tuple)):
        items = ", ".join(_toml_format_value(item) for item in value)
        return f"[{items}]"
    if isinstance(value, dict):
        pairs = ", ".join(f"{_toml_format_key(str(k))} = {_toml_format_value(v)}" for k, v in value.items())
        return f"{{{pairs}}}"
    msg = f"Unsupported TOML value type: {type(value).__name__}"
    raise ValueError(msg)


def _render_toml_entry(servers_key: "str", server_name: "str", entry: "dict[str, Any]") -> "str":
    header_prefix = f"{_toml_format_key(servers_key)}.{_toml_format_key(server_name)}"
    scalar_lines: list[str] = [f"[{header_prefix}]"]
    subtable_blocks: list[str] = []

    for key, value in entry.items():
        if isinstance(value, dict):
            sub_lines = [f"[{header_prefix}.{_toml_format_key(str(key))}]"]
            for sub_key, sub_val in value.items():
                sub_lines.append(f"{_toml_format_key(str(sub_key))} = {_toml_format_value(sub_val)}")
            subtable_blocks.append("\n".join(sub_lines))
        else:
            scalar_lines.append(f"{_toml_format_key(str(key))} = {_toml_format_value(value)}")

    sections = ["\n".join(scalar_lines), *subtable_blocks]
    return "\n\n".join(sections)


def _consume_toml_quoted_segment(text: "str", pos: "int", quote: "str") -> "tuple[str, int]":
    idx = pos + 1
    chars: list[str] = []
    length = len(text)
    escape_map = {
        '"': '"',
        "\\": "\\",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }
    while idx < length:
        ch = text[idx]
        if quote == '"' and ch == "\\":
            idx += 1
            if idx >= length:
                msg = "Unterminated escape sequence in TOML table header."
                raise ValueError(msg)
            esc = text[idx]
            if esc in escape_map:
                chars.append(escape_map[esc])
                idx += 1
            elif esc == "u" and idx + 4 < length:
                chars.append(chr(int(text[idx + 1 : idx + 5], 16)))
                idx += 5
            elif esc == "U" and idx + 8 < length:
                chars.append(chr(int(text[idx + 1 : idx + 9], 16)))
                idx += 9
            else:
                msg = f"Invalid escape \\{esc} in TOML table header."
                raise ValueError(msg)
        elif ch == quote:
            return "".join(chars), idx + 1
        else:
            chars.append(ch)
            idx += 1
    msg = "Unterminated quoted key in TOML table header."
    raise ValueError(msg)


def _parse_toml_table_header(line: "str") -> "tuple[list[str], bool] | None":
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    is_array = stripped.startswith("[[")
    idx = 2 if is_array else 1
    length = len(stripped)
    segments: list[str] = []

    while idx < length:
        while idx < length and stripped[idx] in " \t":
            idx += 1
        if idx >= length:
            msg = f"Malformed TOML table header: {stripped!r}"
            raise ValueError(msg)
        ch = stripped[idx]
        if ch in ('"', "'"):
            seg, idx = _consume_toml_quoted_segment(stripped, idx, ch)
            segments.append(seg)
        else:
            start = idx
            while idx < length and stripped[idx] not in ".] \t":
                idx += 1
            seg = stripped[start:idx]
            if not seg or not _TOML_KEY_SEGMENT_PATTERN.match(seg):
                msg = f"Invalid TOML table key segment in header: {stripped!r}"
                raise ValueError(msg)
            segments.append(seg)
        while idx < length and stripped[idx] in " \t":
            idx += 1
        if idx < length and stripped[idx] == ".":
            idx += 1
            continue
        if is_array and stripped[idx : idx + 2] == "]]":
            idx += 2
            break
        if not is_array and idx < length and stripped[idx] == "]":
            idx += 1
            break
        msg = f"Malformed TOML table header: {stripped!r}"
        raise ValueError(msg)

    trailing = stripped[idx:].strip()
    if trailing and not trailing.startswith("#"):
        msg = f"Unexpected trailing characters in TOML table header: {stripped!r}"
        raise ValueError(msg)
    if not segments:
        msg = f"Empty TOML table header: {stripped!r}"
        raise ValueError(msg)
    return segments, is_array


def _advance_toml_scan_state(
    line: "str",
    multiline_delim: "str | None",
    bracket_depth: "int",
) -> "tuple[str | None, int]":
    idx = 0
    length = len(line)
    while idx < length:
        if multiline_delim is not None:
            if multiline_delim == '"""' and line[idx] == "\\":
                idx += 2
                continue
            if line[idx : idx + 3] == multiline_delim:
                multiline_delim = None
                idx += 3
                continue
            idx += 1
            continue

        ch = line[idx]
        if ch == "#":
            break
        if line[idx : idx + 3] in ('"""', "'''"):
            multiline_delim = line[idx : idx + 3]
            idx += 3
            continue
        if ch == '"':
            idx += 1
            while idx < length:
                if line[idx] == "\\":
                    idx += 2
                    continue
                if line[idx] == '"':
                    idx += 1
                    break
                idx += 1
            continue
        if ch == "'":
            idx += 1
            while idx < length:
                if line[idx] == "'":
                    idx += 1
                    break
                idx += 1
            continue
        if ch in ("[", "{"):
            bracket_depth += 1
        elif ch in ("]", "}") and bracket_depth > 0:
            bracket_depth -= 1
        idx += 1
    return multiline_delim, bracket_depth


def _consume_toml_assignment_segment(stripped: "str", idx: "int") -> "tuple[str, int] | None":
    ch = stripped[idx]
    if ch in ('"', "'"):
        try:
            return _consume_toml_quoted_segment(stripped, idx, ch)
        except ValueError:
            return None
    start = idx
    while idx < len(stripped) and stripped[idx] not in ".= \t":
        idx += 1
    seg = stripped[start:idx]
    if not seg or not _TOML_KEY_SEGMENT_PATTERN.match(seg):
        return None
    return seg, idx


def _parse_toml_assignment_key(line: "str") -> "tuple[list[str], str] | None":
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "[")):
        return None
    idx = 0
    length = len(stripped)
    segments: list[str] = []

    while idx < length:
        while idx < length and stripped[idx] in " \t":
            idx += 1
        if idx >= length:
            break
        parsed_segment = _consume_toml_assignment_segment(stripped, idx)
        if parsed_segment is None:
            break
        seg, idx = parsed_segment
        segments.append(seg)
        while idx < length and stripped[idx] in " \t":
            idx += 1
        if idx < length and stripped[idx] == ".":
            idx += 1
            continue
        if idx < length and stripped[idx] == "=":
            return segments, stripped[idx + 1 :].strip()
        break
    return None


def _is_target_toml_assignment(
    line: "str",
    *,
    current_table: "list[str]",
    servers_key: "str",
    server_name: "str",
    config_path: "Path",
) -> "bool":
    kv = _parse_toml_assignment_key(line)
    if kv is None:
        return False
    key_segments, rhs = kv
    full_key = [*current_table, *key_segments]
    if full_key == [servers_key] and rhs.startswith("{"):
        msg = (
            f"Cannot merge into inline table {servers_key!r} in {config_path}; "
            f"expand [{servers_key}] as a standard TOML table."
        )
        raise ValueError(msg)
    return len(full_key) >= _MIN_SERVER_TABLE_DEPTH and full_key[0] == servers_key and full_key[1] == server_name


def _flush_toml_trailing(output_lines: "list[str]", pending_trailing: "list[str]") -> "None":
    while pending_trailing and not pending_trailing[0].strip():
        pending_trailing.pop(0)
    if pending_trailing and any(item.strip().startswith("#") for item in pending_trailing):
        if output_lines and output_lines[-1] != "":
            output_lines.append("")
        output_lines.extend(pending_trailing)
    elif output_lines and output_lines[-1] != "":
        output_lines.append("")
    pending_trailing.clear()


def _finalize_toml_output_lines(
    output_lines: "list[str]",
    *,
    rendered_block: "str",
    inserted: "bool",
) -> "list[str]":
    if not inserted:
        while output_lines and output_lines[-1] == "":
            output_lines.pop()
        if output_lines:
            output_lines.append("")
        output_lines.extend(rendered_block.splitlines())

    while output_lines and output_lines[-1] == "":
        output_lines.pop()
    return output_lines


def _rewrite_toml_lines(
    lines: "list[str]",
    *,
    servers_key: "str",
    server_name: "str",
    rendered_block: "str",
    config_path: "Path",
) -> "list[str]":
    output_lines: list[str] = []
    pending_trailing: list[str] = []
    current_table: list[str] = []
    in_target = False
    inserted = False
    skipping_kv = False
    multiline_delim: str | None = None
    bracket_depth = 0

    for line in lines:
        at_top_boundary = multiline_delim is None and bracket_depth == 0
        if skipping_kv:
            multiline_delim, bracket_depth = _advance_toml_scan_state(line, multiline_delim, bracket_depth)
            skipping_kv = not (multiline_delim is None and bracket_depth == 0)
            continue

        header = _parse_toml_table_header(line) if at_top_boundary else None
        if header is not None:
            segments, is_array = header
            current_table = [] if is_array else segments
            is_target_section = (
                not is_array
                and len(segments) >= _MIN_SERVER_TABLE_DEPTH
                and segments[0] == servers_key
                and segments[1] == server_name
            )
            if is_target_section:
                if not inserted:
                    if output_lines and output_lines[-1] != "":
                        output_lines.append("")
                    output_lines.extend(rendered_block.splitlines())
                    inserted = True
                pending_trailing.clear()
                in_target = True
            else:
                if in_target:
                    _flush_toml_trailing(output_lines, pending_trailing)
                in_target = False
                output_lines.append(line)
        elif in_target:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                pending_trailing.append(line)
            else:
                pending_trailing.clear()
        elif at_top_boundary and _is_target_toml_assignment(
            line,
            current_table=current_table,
            servers_key=servers_key,
            server_name=server_name,
            config_path=config_path,
        ):
            multiline_delim, bracket_depth = _advance_toml_scan_state(line, multiline_delim, bracket_depth)
            skipping_kv = multiline_delim is not None or bracket_depth != 0
            continue
        else:
            output_lines.append(line)

        multiline_delim, bracket_depth = _advance_toml_scan_state(line, multiline_delim, bracket_depth)

    if multiline_delim is not None or bracket_depth != 0:
        msg = f"Malformed TOML in {config_path}: unterminated multiline string or array."
        raise ValueError(msg)

    return _finalize_toml_output_lines(output_lines, rendered_block=rendered_block, inserted=inserted)


def _merge_toml_server_section(
    existing_text: "str",
    *,
    servers_key: "str",
    server_name: "str",
    entry: "dict[str, Any]",
    config_path: "Path",
) -> "str":
    toml_mod = _load_toml_module()
    has_existing = bool(existing_text.strip())
    if has_existing and toml_mod is not None:
        try:
            parsed = toml_mod.loads(existing_text)
        except Exception as exc:
            msg = f"Malformed TOML in {config_path}: {exc}"
            raise ValueError(msg) from exc
        if servers_key in parsed and not isinstance(parsed[servers_key], dict):
            msg = f"Expected {servers_key!r} to be a TOML table in {config_path}."
            raise ValueError(msg)

    rendered_block = _render_toml_entry(servers_key, server_name, entry)
    if not has_existing:
        rendered = rendered_block + "\n"
        _validate_rendered_toml(rendered, toml_mod=toml_mod, had_existing_content=False)
        return rendered

    output_lines = _rewrite_toml_lines(
        existing_text.splitlines(),
        servers_key=servers_key,
        server_name=server_name,
        rendered_block=rendered_block,
        config_path=config_path,
    )
    rendered = "\n".join(output_lines) + "\n"
    _validate_rendered_toml(rendered, toml_mod=toml_mod, had_existing_content=True)
    return rendered


def _validate_rendered_toml(
    rendered: "str",
    *,
    toml_mod: "Any | None",
    had_existing_content: "bool" = False,
) -> "None":
    if toml_mod is None:
        if had_existing_content:
            msg = (
                "Cannot safely update a non-empty TOML configuration without a TOML parser; "
                "use Python 3.11+ (tomllib) or install 'tomli' (`uv add tomli`)."
            )
            raise ValueError(msg)
        return
    try:
        toml_mod.loads(rendered)
    except Exception as exc:
        msg = f"Generated invalid TOML configuration: {exc}"
        raise ValueError(msg) from exc


def _merge_json_server_entry(
    existing_text: "str",
    *,
    servers_key: "str",
    server_name: "str",
    entry: "dict[str, Any]",
    config_path: "Path",
) -> "str":
    if not existing_text.strip():
        root_obj: dict[str, Any] = {}
    else:
        try:
            decoded = decode_json(existing_text)
        except Exception as exc:
            msg = f"Malformed JSON in {config_path}: {exc}"
            raise ValueError(msg) from exc
        if not isinstance(decoded, dict):
            msg = f"Expected a JSON object at root of {config_path}."
            raise ValueError(msg)
        root_obj = dict(decoded)

    existing_servers = root_obj.get(servers_key)
    if existing_servers is None:
        servers_map: dict[str, Any] = {}
    elif isinstance(existing_servers, dict):
        servers_map = dict(existing_servers)
    else:
        msg = f"Expected {servers_key!r} to be a JSON object in {config_path}."
        raise ValueError(msg)

    servers_map[server_name] = entry
    root_obj[servers_key] = servers_map
    rendered = format_json(root_obj, indent=2) + "\n"
    decode_json(rendered)
    return rendered


def _resolve_claude_desktop_user_path(*, home: "Path | None", platform_name: "str | None") -> "Path":
    base_home = Path(home) if home is not None else Path.home()
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    if plat.startswith("darwin") or plat == "macos":
        return base_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if plat.startswith("win"):
        appdata = os.environ.get("APPDATA") if home is None else None
        base_dir = Path(appdata) if appdata else base_home / "AppData" / "Roaming"
        return base_dir / "Claude" / "claude_desktop_config.json"
    return base_home / ".config" / "Claude" / "claude_desktop_config.json"


def resolve_host_config_path(
    target: "HostTargetName",
    *,
    scope: "Literal['user', 'project']" = "user",
    config_path: "Path | str | None" = None,
    home: "Path | None" = None,
    cwd: "Path | None" = None,
    platform_name: "str | None" = None,
) -> "Path":
    """Resolve the configuration file path for an MCP host target.

    Args:
        target: Canonical MCP host target name.
        scope: Configuration scope (`"user"` or `"project"`).
        config_path: Optional explicit configuration file override.
        home: Optional user home directory override for deterministic path resolution.
        cwd: Optional working directory override for `"project"` scope.
        platform_name: Optional platform string override (`"linux"`, `"darwin"`, `"win32"`).

    Returns:
        Resolved `Path` to the host configuration file.

    Raises:
        ValueError: If `target`, `scope`, or `config_path` is invalid, or if the host does not support `"project"` scope.
    """
    if target not in HOST_TARGETS:
        msg = f"Unsupported host target {target!r}; expected one of {', '.join(HOST_TARGETS)}."
        raise ValueError(msg)
    if scope not in {"user", "project"}:
        msg = f"Unsupported scope {scope!r}; expected 'user' or 'project'."  # type: ignore[unreachable]
        raise ValueError(msg)

    if config_path is not None:
        if isinstance(config_path, str) and not config_path.strip():
            msg = "--config-path cannot be empty."
            raise ValueError(msg)
        return Path(config_path).expanduser()

    spec = HOST_TARGETS[target]
    if scope == "project":
        if not spec.supports_project_scope:
            msg = f"Host target {target!r} ({spec.display_name}) does not support project scope."
            raise ValueError(msg)
        base_cwd = Path(cwd) if cwd is not None else Path.cwd()
        return base_cwd.joinpath(*_PROJECT_PATH_PARTS[target])

    static_parts = _USER_STATIC_PATH_PARTS.get(target)
    if static_parts is not None:
        base_home = Path(home) if home is not None else Path.home()
        return base_home.joinpath(*static_parts)

    return _resolve_claude_desktop_user_path(home=home, platform_name=platform_name)


def plan_host_install(
    *,
    target: "HostTargetName",
    server_name: "str",
    mode: "Literal['stdio', 'bridge', 'http']" = "stdio",
    app_path: "str | None" = None,
    base_path: "str" = "/mcp",
    endpoint: "str | None" = None,
    base_url: "str | None" = None,
    runner: "Literal['litestar', 'uv', 'python']" = "litestar",
    scope: "Literal['user', 'project']" = "user",
    config_path: "Path | str | None" = None,
    config_format: "Literal['auto', 'json', 'toml']" = "auto",
    bearer_env: "str | None" = None,
    headers: "Mapping[str, str] | None" = None,
    env_vars: "Mapping[str, str] | None" = None,
    force: "bool" = False,
    home: "Path | None" = None,
    cwd: "Path | None" = None,
    platform_name: "str | None" = None,
) -> "InstallPlan":
    """Build a validated host configuration update plan without writing to disk.

    Args:
        target: Canonical MCP host target name.
        server_name: Server entry name inside the host configuration.
        mode: Transport mode (`"stdio"`, `"bridge"`, or `"http"`).
        app_path: Optional Litestar application import path (`module:app`).
        base_path: Mounted MCP route prefix used with `--base-url`.
        endpoint: Optional full Streamable HTTP endpoint URL.
        base_url: Optional base URL of a running Litestar server.
        runner: Command runner used for `"stdio"` or `"bridge"` entries.
        scope: Configuration scope (`"user"` or `"project"`).
        config_path: Optional explicit configuration file path override.
        config_format: File serialization format (`"auto"`, `"json"`, or `"toml"`).
        bearer_env: Optional environment variable name forwarded via `--bearer-env`.
        headers: Optional static HTTP headers mapping.
        env_vars: Optional environment variables mapping for subprocess entries.
        force: Allow writing HTTP entries on stdio-only hosts.
        home: Optional user home directory override.
        cwd: Optional working directory override.
        platform_name: Optional platform string override.

    Returns:
        Immutable `InstallPlan` describing the entry and full rendered config content.

    Raises:
        ValueError: If any argument, target compatibility rule, or existing config file is invalid.
    """
    if target not in HOST_TARGETS:
        msg = f"Unsupported host target {target!r}; expected one of {', '.join(HOST_TARGETS)}."
        raise ValueError(msg)
    if config_format not in {"auto", "json", "toml"}:
        msg = f"Unsupported config format {config_format!r}; expected 'auto', 'json', or 'toml'."  # type: ignore[unreachable]
        raise ValueError(msg)

    _validate_no_control_chars(server_name, label="server_name")
    cleaned_server_name = server_name.strip()
    if not cleaned_server_name:
        msg = "Server name cannot be empty."
        raise ValueError(msg)

    cleaned_app_path: str | None = None
    if app_path is not None:
        _validate_no_control_chars(app_path, label="app_path")
        cleaned_app_path = app_path.strip()
        if not cleaned_app_path:
            msg = "--app-path cannot be empty."
            raise ValueError(msg)

    if bearer_env is not None:
        _validate_no_control_chars(bearer_env, label="bearer_env")
        if not _ENV_VAR_PATTERN.match(bearer_env):
            msg = f"Invalid --bearer-env identifier {bearer_env!r}; expected an environment variable name."
            raise ValueError(msg)

    validated_headers = _validate_headers(headers)
    validated_env_vars = _validate_env_vars(env_vars)

    spec = HOST_TARGETS[target]
    entry = _build_entry(
        spec=spec,
        mode=mode,
        runner=runner,
        app_path=cleaned_app_path,
        base_path=base_path,
        endpoint=endpoint,
        base_url=base_url,
        bearer_env=bearer_env,
        headers=validated_headers,
        env_vars=validated_env_vars,
        force=force,
    )

    resolved_path = resolve_host_config_path(
        target,
        scope=scope,
        config_path=config_path,
        home=home,
        cwd=cwd,
        platform_name=platform_name,
    )

    resolved_format: Literal["json", "toml"]
    if config_format == "auto":
        resolved_format = "toml" if resolved_path.suffix.lower() == ".toml" else spec.default_format
    else:
        resolved_format = config_format

    if resolved_path.is_dir():
        msg = f"Target configuration path {resolved_path} is a directory."
        raise ValueError(msg)

    existed = resolved_path.exists()
    existing_text = resolved_path.read_text(encoding="utf-8") if existed else ""

    if resolved_format == "toml":
        toml_servers_key = "mcp_servers" if spec.servers_key == "mcpServers" else spec.servers_key
        rendered_content = _merge_toml_server_section(
            existing_text,
            servers_key=toml_servers_key,
            server_name=cleaned_server_name,
            entry=entry,
            config_path=resolved_path,
        )
    else:
        rendered_content = _merge_json_server_entry(
            existing_text,
            servers_key=spec.servers_key,
            server_name=cleaned_server_name,
            entry=entry,
            config_path=resolved_path,
        )

    changed = (not existed) or (rendered_content != existing_text)
    return InstallPlan(
        target=target,
        server_name=cleaned_server_name,
        mode=mode,
        config_path=str(resolved_path),
        config_format=resolved_format,
        entry=entry,
        rendered_content=rendered_content,
        existed=existed,
        changed=changed,
    )


def _atomic_write_bytes(
    target_path: "Path",
    data: "bytes",
    *,
    mode_source: "Path | None" = None,
) -> "None":
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            delete=False,
            prefix=".litestar-mcp-",
            suffix=".tmp",
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode_source is not None and mode_source.exists():
            shutil.copymode(mode_source, tmp_path)
        tmp_path.replace(target_path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def apply_host_install(
    plan: "InstallPlan",
    *,
    dry_run: "bool" = False,
    backup: "bool" = True,
) -> "InstallResult":
    """Apply a planned MCP host configuration update atomically to disk.

    Args:
        plan: Install plan produced by `plan_host_install`.
        dry_run: When `True`, skip all filesystem writes and return `"dry-run"`.
        backup: When `True`, write a sibling `.bak` copy before overwriting an existing file.

    Returns:
        `InstallResult` describing the resulting file status and optional backup path.
    """
    if dry_run:
        return InstallResult(
            target=plan.target,
            server_name=plan.server_name,
            config_path=plan.config_path,
            status="dry-run",
            backup_path=None,
        )

    if not plan.changed:
        return InstallResult(
            target=plan.target,
            server_name=plan.server_name,
            config_path=plan.config_path,
            status="unchanged",
            backup_path=None,
        )

    target_path = Path(plan.config_path)
    if target_path.is_symlink():
        msg = f"Refusing to write through symlinked configuration path {target_path}."
        raise ValueError(msg)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_existed = target_path.exists()

    backup_path_str: str | None = None
    if backup and target_existed:
        bak_path = target_path.with_name(f"{target_path.name}.bak")
        if bak_path.is_symlink():
            msg = f"Refusing to write through symlinked backup path {bak_path}."
            raise ValueError(msg)
        _atomic_write_bytes(bak_path, target_path.read_bytes(), mode_source=target_path)
        backup_path_str = str(bak_path)

    _atomic_write_bytes(
        target_path,
        plan.rendered_content.encode("utf-8"),
        mode_source=target_path if target_existed else None,
    )
    return InstallResult(
        target=plan.target,
        server_name=plan.server_name,
        config_path=plan.config_path,
        status="updated" if target_existed else "created",
        backup_path=backup_path_str,
    )


def _parse_header_options(header_values: "tuple[str, ...]") -> "dict[str, str]":
    parsed: dict[str, str] = {}
    for item in header_values:
        if ":" not in item:
            msg = "Headers must use 'Name: value' format."
            raise click.BadParameter(msg, param_hint="--header")
        name, value = item.split(":", 1)
        cleaned_name = name.strip()
        if not cleaned_name:
            msg = "Header name cannot be empty."
            raise click.BadParameter(msg, param_hint="--header")
        parsed[cleaned_name] = value.strip()
    return parsed


def _parse_env_options(env_values: "tuple[str, ...]") -> "dict[str, str]":
    parsed: dict[str, str] = {}
    for item in env_values:
        if "=" not in item:
            msg = "Environment variables must use 'KEY=VALUE' format."
            raise click.BadParameter(msg, param_hint="--env")
        key, value = item.split("=", 1)
        cleaned_key = key.strip()
        if not cleaned_key:
            msg = "Environment variable name cannot be empty."
            raise click.BadParameter(msg, param_hint="--env")
        parsed[cleaned_key] = value
    return parsed


@click.command(name="install")
@click.argument("target", type=click.Choice(tuple(HOST_TARGETS), case_sensitive=False))
@click.option(
    "--mode",
    type=click.Choice(["stdio", "bridge", "http"], case_sensitive=False),
    default="stdio",
    show_default=True,
    help="MCP client transport mode.",
)
@click.option(
    "--runner",
    type=click.Choice(["litestar", "uv", "python"], case_sensitive=False),
    default="litestar",
    show_default=True,
    help="Command runner used for stdio or bridge entries.",
)
@click.option(
    "--scope",
    type=click.Choice(["user", "project"], case_sensitive=False),
    default="user",
    show_default=True,
    help="Configuration scope.",
)
@click.option("--config-path", default=None, help="Explicit host configuration file path override.")
@click.option(
    "--format",
    "config_format",
    type=click.Choice(["auto", "json", "toml"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Target configuration file format.",
)
@click.option("--name", "server_name", default="litestar-mcp", show_default=True, help="Registered MCP server name.")
@click.option("--app-path", default=None, help="Litestar application import path (module:app).")
@click.option("--endpoint", default=None, help="Full MCP Streamable HTTP endpoint URL.")
@click.option("--base-url", default=None, help="Base URL of the running Litestar application.")
@click.option("--bearer-env", default=None, help="Environment variable containing the bearer token.")
@click.option("--header", "header_values", multiple=True, help="Static HTTP header as 'Name: value'.")
@click.option("--env", "env_values", multiple=True, help="Subprocess environment variable as 'KEY=VALUE'.")
@click.option("--dry-run", is_flag=True, default=False, help="Preview the configuration without writing files.")
@click.option(
    "--backup/--no-backup",
    default=True,
    show_default=True,
    help="Create a .bak backup before overwriting an existing file.",
)
@click.option("--force", is_flag=True, default=False, help="Allow HTTP entries on stdio-only hosts.")
@click.pass_context
def install_command(
    ctx: "click.Context",
    target: "str",
    mode: "str",
    runner: "str",
    scope: "str",
    config_path: "str | None",
    config_format: "str",
    server_name: "str",
    app_path: "str | None",
    endpoint: "str | None",
    base_url: "str | None",
    bearer_env: "str | None",
    header_values: "tuple[str, ...]",
    env_values: "tuple[str, ...]",
    dry_run: "bool",
    backup: "bool",
    force: "bool",
) -> "None":
    """Register this Litestar MCP server in a local MCP client configuration."""
    from litestar_mcp.mcp.cli import _get_ctx_env, _get_ctx_plugin

    resolved_app_path = app_path
    base_path = "/mcp"
    if ctx.obj is not None:
        with contextlib.suppress(RuntimeError, KeyError, AttributeError, TypeError):
            env = _get_ctx_env(ctx)
            if resolved_app_path is None and env is not None:
                env_app_path = getattr(env, "app_path", None)
                if isinstance(env_app_path, str) and env_app_path.strip():
                    resolved_app_path = env_app_path
        with contextlib.suppress(RuntimeError, KeyError, AttributeError, TypeError):
            plugin = _get_ctx_plugin(ctx)
            base_path = plugin.config.base_path

    parsed_headers = _parse_header_options(header_values)
    parsed_env_vars = _parse_env_options(env_values)

    try:
        plan = plan_host_install(
            target=cast("HostTargetName", target.lower()),
            server_name=server_name,
            mode=cast("Literal['stdio', 'bridge', 'http']", mode.lower()),
            app_path=resolved_app_path,
            base_path=base_path,
            endpoint=endpoint,
            base_url=base_url,
            runner=cast("Literal['litestar', 'uv', 'python']", runner.lower()),
            scope=cast("Literal['user', 'project']", scope.lower()),
            config_path=config_path,
            config_format=cast("Literal['auto', 'json', 'toml']", config_format.lower()),
            bearer_env=bearer_env,
            headers=parsed_headers or None,
            env_vars=parsed_env_vars or None,
            force=force,
        )
        result = apply_host_install(plan, dry_run=dry_run, backup=backup)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Target: {HOST_TARGETS[plan.target].display_name} ({plan.target})")
    click.echo(f"Config: {result.config_path} [{plan.config_format}]")
    click.echo(f"Status: {result.status}")
    if result.backup_path is not None:
        click.echo(f"Backup: {result.backup_path}")
    if dry_run:
        click.echo(plan.rendered_content.rstrip("\n"))

"""Google AI Studio Build project introspection and path-traversal safe exporter."""

import asyncio
import re
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast

import msgspec

from litestar_mcp.mcp.ui._aistudio_templates import render_aistudio_project_files
from litestar_mcp.mcp.ui.a2ui import A2UI_EXTENSION, A2UI_URI_SCHEME

if TYPE_CHECKING:
    from litestar import Litestar

    from litestar_mcp.mcp.app import MCP
    from litestar_mcp.mcp.plugin import LitestarMCP

__all__ = (
    "AIStudioExportConfig",
    "AIStudioExportResult",
    "AIStudioExportSpec",
    "AIStudioSurfaceLink",
    "export_aistudio_project",
    "inspect_app_for_aistudio",
    "render_aistudio_files",
)

_FIXED_ZIP_DATE_TIME: tuple[int, int, int, int, int, int] = (2026, 1, 1, 0, 0, 0)
_ZIP_FILE_EXTERNAL_ATTR: int = 0o644 << 16
_UI_URI_SCHEME: str = "ui://"
_MCP_APP_HTML_MIME_PREFIX: str = "text/html;profile=mcp-app"


class AIStudioExportConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Customization options for exporting a Litestar MCP app to Google AI Studio Build."""

    app_name: "str | None" = None
    """Optional display name override for `metadata.json` and `package.json`; defaults to OpenAPI title or `MCPConfig.name`."""
    description: "str | None" = None
    """Optional description override for `metadata.json` and `README.md`."""
    include_app_only_tools: "bool" = True
    """Whether to include app-only tools (including `visibility: ["app"]` UI tools) in the exported catalog."""
    extra_files: "dict[str, str]" = msgspec.field(default_factory=dict)
    """Optional additional relative POSIX paths and UTF-8 contents validated and merged into the exported project."""


class AIStudioSurfaceLink(msgspec.Struct, frozen=True, kw_only=True):
    """Linkage between an MCP tool or resource and its A2UI / SEP-1865 UI surface URIs."""

    surface_id: "str"
    """Logical identifier for the UI surface."""
    tool_name: "str | None" = None
    """Optional MCP tool name linked to this surface."""
    a2ui_uri: "str | None" = None
    """Optional `a2ui://` layout template resource URI."""
    mcp_app_uri: "str | None" = None
    """Optional SEP-1865 `ui://` HTML fallback resource URI."""
    structured_content_surface_id: "str | None" = None
    """Optional target surface ID bound to root `structuredContent`."""


class AIStudioExportSpec(msgspec.Struct, frozen=True, kw_only=True):
    """Introspected MCP application catalog ready for Google AI Studio Build code generation."""

    app_name: "str"
    """Resolved application display name."""
    description: "str"
    """Resolved application description."""
    base_path: "str"
    """MCP Streamable HTTP route base path (for example `"/mcp"`)."""
    tools: "tuple[dict[str, Any], ...]" = ()
    """Discovered MCP tool descriptors."""
    resources: "tuple[dict[str, Any], ...]" = ()
    """Discovered static and templated MCP resource descriptors."""
    prompts: "tuple[dict[str, Any], ...]" = ()
    """Discovered MCP prompt descriptors."""
    skills: "tuple[dict[str, Any], ...]" = ()
    """Discovered MCP skill descriptors."""
    surfaces: "tuple[AIStudioSurfaceLink, ...]" = ()
    """Discovered A2UI v1.0 and SEP-1865 MCP Apps surface linkages."""


class AIStudioExportResult(msgspec.Struct, frozen=True, kw_only=True):
    """Summary returned after writing an exported Google AI Studio Build project."""

    output_path: "Path"
    """Resolved path to the written output directory or `.zip` archive."""
    output_format: "Literal['dir', 'zip']"
    """Resolved output format (`"dir"` or `"zip"`)."""
    files_written: "tuple[str, ...]"
    """Sorted relative POSIX file paths written into the output."""
    tool_count: "int"
    """Number of exported MCP tools."""
    resource_count: "int"
    """Number of exported MCP resources and resource templates."""
    prompt_count: "int"
    """Number of exported MCP prompts."""
    skill_count: "int"
    """Number of exported MCP skills."""
    surface_count: "int"
    """Number of exported A2UI and SEP-1865 UI surfaces."""


def _attach_descriptor_fields(
    entry: "dict[str, Any]",
    *,
    title: "str | None",
    icons: "list[dict[str, Any]] | None",
    meta: "dict[str, Any] | None",
) -> "None":
    """Attach optional `title`, `icons`, and `_meta` fields onto an MCP descriptor."""
    if title is not None:
        entry["title"] = title
    if icons is not None:
        entry["icons"] = icons
    if meta is not None:
        entry["_meta"] = meta


def _surface_id_from_uri(uri: "str", *, fallback: "str") -> "str":
    """Derive a stable surface identifier from a UI resource URI."""
    raw_tail = uri.split("://", 1)[1] if "://" in uri else uri
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_tail).strip("-")
    return cleaned or fallback


def _collect_surfaces(
    tools: "tuple[dict[str, Any], ...]",
    resources: "tuple[dict[str, Any], ...]",
) -> "tuple[AIStudioSurfaceLink, ...]":
    """Extract linked A2UI and SEP-1865 UI surfaces from discovered tools and resources."""
    surfaces: list[AIStudioSurfaceLink] = []
    linked_uris: set[str] = set()

    for tool in tools:
        tool_name = str(tool.get("name") or "")
        raw_meta = tool.get("_meta")
        if not isinstance(raw_meta, Mapping):
            continue
        raw_a2ui = raw_meta.get(A2UI_EXTENSION)
        a2ui_ns = raw_a2ui if isinstance(raw_a2ui, Mapping) else {}
        raw_ui = raw_meta.get("ui")
        ui_ns = raw_ui if isinstance(raw_ui, Mapping) else {}

        raw_a2ui_uri = a2ui_ns.get("resourceUri")
        a2ui_uri = raw_a2ui_uri if isinstance(raw_a2ui_uri, str) and raw_a2ui_uri else None
        raw_mcp_app_uri = ui_ns.get("resourceUri")
        mcp_app_uri = raw_mcp_app_uri if isinstance(raw_mcp_app_uri, str) and raw_mcp_app_uri else None
        raw_sc_surface = a2ui_ns.get("structuredContentSurfaceId")
        structured_surface_id = raw_sc_surface if isinstance(raw_sc_surface, str) and raw_sc_surface else None

        if a2ui_uri is None and mcp_app_uri is None and structured_surface_id is None:
            continue

        if structured_surface_id is not None:
            surface_id = structured_surface_id
        elif a2ui_uri is not None:
            surface_id = _surface_id_from_uri(a2ui_uri, fallback=tool_name or "surface")
        elif mcp_app_uri is not None:
            surface_id = _surface_id_from_uri(mcp_app_uri, fallback=tool_name or "surface")
        else:
            surface_id = tool_name or "surface"

        if a2ui_uri is not None:
            linked_uris.add(a2ui_uri)
        if mcp_app_uri is not None:
            linked_uris.add(mcp_app_uri)

        surfaces.append(
            AIStudioSurfaceLink(
                surface_id=surface_id,
                tool_name=tool_name or None,
                a2ui_uri=a2ui_uri,
                mcp_app_uri=mcp_app_uri,
                structured_content_surface_id=structured_surface_id,
            )
        )

    for resource in resources:
        raw_uri = resource.get("uri") or resource.get("uriTemplate")
        if not isinstance(raw_uri, str) or not raw_uri or raw_uri in linked_uris:
            continue
        lowered_uri = raw_uri.lower()
        mime_type = str(resource.get("mimeType") or "").lower()
        is_a2ui = lowered_uri.startswith(A2UI_URI_SCHEME) or mime_type == "application/a2ui+json"
        is_mcp_app = lowered_uri.startswith(_UI_URI_SCHEME) or mime_type.startswith(_MCP_APP_HTML_MIME_PREFIX)
        if not is_a2ui and not is_mcp_app:
            continue

        fallback_name = str(resource.get("name") or "surface")
        surfaces.append(
            AIStudioSurfaceLink(
                surface_id=_surface_id_from_uri(raw_uri, fallback=fallback_name),
                tool_name=None,
                a2ui_uri=raw_uri if is_a2ui else None,
                mcp_app_uri=raw_uri if is_mcp_app else None,
                structured_content_surface_id=None,
            )
        )

    return tuple(surfaces)


def _resolve_app_and_plugin(
    app_or_plugin: "Litestar | LitestarMCP | MCP",
) -> "tuple[Litestar | None, LitestarMCP]":
    """Resolve `(app_ref, plugin)` from a `Litestar`, `LitestarMCP`, or `MCP` object."""
    from litestar import Litestar

    from litestar_mcp.mcp.app import MCP
    from litestar_mcp.mcp.plugin import LitestarMCP

    raw_target: object = app_or_plugin
    if isinstance(raw_target, Litestar):
        try:
            return raw_target, raw_target.plugins.get(LitestarMCP)
        except KeyError as exc:
            msg = "Litestar application does not register a LitestarMCP plugin."
            raise RuntimeError(msg) from exc
    if isinstance(raw_target, LitestarMCP):
        return getattr(raw_target, "_app", None), raw_target
    if isinstance(raw_target, MCP):
        return raw_target.app, raw_target.plugin
    msg = f"Expected Litestar, LitestarMCP, or MCP instance, got {type(raw_target).__name__}"
    raise TypeError(msg)


def _collect_resources(plugin: "LitestarMCP") -> "tuple[dict[str, Any], ...]":
    """Collect visible static resources and resource templates from a `LitestarMCP` plugin."""
    from litestar_mcp.mcp.registry import resolve_descriptor_fields
    from litestar_mcp.mcp.service import _resource_mime_type, _resource_uri
    from litestar_mcp.utils import get_handler_function, handler_tags, render_description, should_include_handler

    resources_list: list[dict[str, Any]] = []
    for name, handler in sorted(plugin.discovered_resources.items()):
        if not should_include_handler(name, handler_tags(handler), plugin.config):
            continue
        fn = get_handler_function(handler)
        uri = _resource_uri(name, handler, plugin.config)
        resource_entry: dict[str, Any] = {
            "uri": uri,
            "name": name,
            "description": render_description(
                handler,
                fn,
                kind="resource",
                fallback_name=name,
                opt_keys=plugin.config.opt_keys,
            ),
            "mimeType": _resource_mime_type(handler, plugin.config, uri=uri),
        }
        title, icons, meta = resolve_descriptor_fields(handler, kind="resource", opt_keys=plugin.config.opt_keys)
        _attach_descriptor_fields(resource_entry, title=title, icons=icons, meta=meta)
        resources_list.append(resource_entry)

    for _, template_entry in sorted(plugin.registry.templates.items()):
        if not should_include_handler(template_entry.name, handler_tags(template_entry.handler), plugin.config):
            continue
        fn = get_handler_function(template_entry.handler)
        template_dict: dict[str, Any] = {
            "uriTemplate": template_entry.template,
            "name": template_entry.name,
            "description": render_description(
                template_entry.handler,
                fn,
                kind="resource",
                fallback_name=template_entry.name,
                opt_keys=plugin.config.opt_keys,
            ),
            "mimeType": _resource_mime_type(template_entry.handler, plugin.config, uri=template_entry.template),
        }
        title, icons, meta = resolve_descriptor_fields(
            template_entry.handler,
            kind="resource",
            opt_keys=plugin.config.opt_keys,
            override_source=template_entry,
        )
        _attach_descriptor_fields(template_dict, title=title, icons=icons, meta=meta)
        resources_list.append(template_dict)
    return tuple(resources_list)


def _collect_skills(plugin: "LitestarMCP") -> "tuple[dict[str, Any], ...]":
    """Collect visible MCP skill descriptors without conflicting with an active event loop."""
    if plugin.skill_catalog is None:
        return ()

    from litestar_mcp.utils import should_include_handler

    try:
        asyncio.get_running_loop()
        loop_running = True
    except RuntimeError:
        loop_running = False
    discovered_skills = (
        plugin.skill_catalog.preloaded_skills() if loop_running else asyncio.run(plugin.skill_catalog.list_skills(None))
    )
    return tuple(
        skill.to_entry()
        for skill in discovered_skills
        if should_include_handler(skill.name, set(skill.tags), plugin.config)
    )


def inspect_app_for_aistudio(
    app_or_plugin: "Litestar | LitestarMCP | MCP",
    *,
    config: "AIStudioExportConfig | None" = None,
) -> "AIStudioExportSpec":
    """Introspect a Litestar, `LitestarMCP`, or `MCP` application for AI Studio export.

    Args:
        app_or_plugin: Target `Litestar` application, `LitestarMCP` plugin, or standalone `MCP` wrapper.
        config: Optional `AIStudioExportConfig` customization overrides.

    Returns:
        Populated `AIStudioExportSpec` containing tools, resources, prompts, skills, and UI surfaces.

    Raises:
        RuntimeError: When a `Litestar` app does not register `LitestarMCP`.
        TypeError: When `app_or_plugin` is not `Litestar`, `LitestarMCP`, or `MCP`.
    """
    from litestar_mcp.mcp.registry import render_prompt_entry, should_include_prompt
    from litestar_mcp.mcp.service import MCPHandlerService

    cfg = config if config is not None else AIStudioExportConfig()
    app_ref, plugin = _resolve_app_and_plugin(app_or_plugin)

    service_app_ref = (
        app_ref if app_ref is not None or plugin.config.tool_request_state is None else SimpleNamespace(state={})
    )
    service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=cast("Litestar", service_app_ref),
        registry=plugin.registry,
        task_store=plugin.task_store,
        skill_catalog=plugin.skill_catalog,
    )

    openapi = getattr(app_ref, "openapi_config", None)
    openapi_title = openapi.title if openapi is not None and getattr(openapi, "title", None) else None
    openapi_description = openapi.description if openapi is not None and getattr(openapi, "description", None) else None
    app_name = cfg.app_name or plugin.config.name or openapi_title or "Litestar MCP Studio App"
    description = (
        cfg.description
        or plugin.config.instructions
        or openapi_description
        or f"Google AI Studio Build frontend for {app_name}."
    )
    base_path = plugin.config.base_path or "/mcp"

    tools = tuple(service.build_tool_entries(include_app_only=cfg.include_app_only_tools))
    resources = _collect_resources(plugin)
    prompts = tuple(
        render_prompt_entry(registration, plugin.config)
        for _, registration in sorted(plugin.discovered_prompts.items())
        if should_include_prompt(registration, plugin.config)
    )
    skills = _collect_skills(plugin)
    surfaces = _collect_surfaces(tools, resources)

    return AIStudioExportSpec(
        app_name=app_name,
        description=description,
        base_path=base_path,
        tools=tools,
        resources=resources,
        prompts=prompts,
        skills=skills,
        surfaces=surfaces,
    )


def _validate_relative_export_path(rel_path: "str") -> "PurePosixPath":
    """Validate that a relative export path stays strictly inside the target export root."""
    if not isinstance(rel_path, str) or not rel_path:
        msg = "Export path must be a non-empty relative POSIX path."
        raise ValueError(msg)
    if "\x00" in rel_path:
        msg = f"Export path must not contain NUL bytes: {rel_path!r}"
        raise ValueError(msg)
    if "\\" in rel_path:
        msg = f"Export path must use POSIX forward slashes, not backslashes: {rel_path!r}"
        raise ValueError(msg)
    if rel_path.startswith("/") or rel_path.endswith("/"):
        msg = f"Export path must be a relative file path without leading or trailing slashes: {rel_path!r}"
        raise ValueError(msg)
    raw_segments = rel_path.split("/")
    if any(segment in {"", ".", ".."} for segment in raw_segments):
        msg = f"Export path contains disallowed empty or dot segments: {rel_path!r}"
        raise ValueError(msg)
    posix_path = PurePosixPath(rel_path)
    parts = posix_path.parts
    if posix_path.is_absolute() or not parts:
        msg = f"Export path must be relative: {rel_path!r}"
        raise ValueError(msg)
    if ":" in parts[0]:
        msg = f"Export path must not contain a drive or scheme prefix: {rel_path!r}"
        raise ValueError(msg)
    if any(part in {".", ".."} for part in parts):
        msg = f"Export path contains traversal segments: {rel_path!r}"
        raise ValueError(msg)
    return posix_path


def render_aistudio_files(
    spec: "AIStudioExportSpec",
    *,
    extra_files: "Mapping[str, str] | None" = None,
) -> "dict[str, str]":
    """Render and validate all relative POSIX file paths for an AI Studio Build project.

    Args:
        spec: Introspected `AIStudioExportSpec` describing the MCP server.
        extra_files: Optional additional relative POSIX paths and UTF-8 contents to merge.

    Returns:
        Sorted mapping of validated relative POSIX paths to UTF-8 file contents.

    Raises:
        ValueError: When any generated or extra file path fails relative path validation.
        TypeError: When an `extra_files` value is not a string.
    """
    rendered = render_aistudio_project_files(
        app_name=spec.app_name,
        description=spec.description,
        base_path=spec.base_path,
        tools=spec.tools,
        resources=spec.resources,
        prompts=spec.prompts,
        skills=spec.skills,
        surfaces=spec.surfaces,
    )
    merged: dict[str, str] = {}
    for rel_path, content in rendered.items():
        validated = _validate_relative_export_path(rel_path)
        merged[validated.as_posix()] = content
    if extra_files is not None:
        for rel_path, content in extra_files.items():
            validated = _validate_relative_export_path(rel_path)
            raw_content: object = content
            if not isinstance(raw_content, str):
                msg = f"Extra file content for {rel_path!r} must be a str, got {type(raw_content).__name__}"
                raise TypeError(msg)
            merged[validated.as_posix()] = raw_content
    return dict(sorted(merged.items()))


def _write_aistudio_zip(
    output_path: "Path",
    validated_entries: "list[tuple[PurePosixPath, str]]",
    *,
    overwrite: "bool",
) -> "Path":
    """Write validated project files into a deterministic stdlib ZIP archive."""
    if output_path.is_symlink():
        msg = f"Refusing to write ZIP archive to symlink path: {output_path}"
        raise ValueError(msg)
    if output_path.exists():
        if output_path.is_dir():
            msg = f"Output path exists and is a directory: {output_path}"
            raise IsADirectoryError(msg)
        if not overwrite:
            msg = f"Output ZIP archive already exists: {output_path}"
            raise FileExistsError(msg)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for validated, content in validated_entries:
            info = zipfile.ZipInfo(filename=validated.as_posix(), date_time=_FIXED_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = _ZIP_FILE_EXTERNAL_ATTR
            archive.writestr(info, content.encode("utf-8"))
    return output_path.resolve()


def _write_aistudio_dir(
    output_path: "Path",
    validated_entries: "list[tuple[PurePosixPath, str]]",
    *,
    overwrite: "bool",
) -> "Path":
    """Validate directory symlinks/containment and write exported project files."""
    if output_path.is_symlink():
        msg = f"Refusing to export to symlinked output directory: {output_path}"
        raise ValueError(msg)
    if output_path.exists():
        if not output_path.is_dir():
            msg = f"Output path exists and is not a directory: {output_path}"
            raise FileExistsError(msg)
        if not overwrite and any(output_path.iterdir()):
            msg = f"Output directory already exists and is not empty: {output_path}"
            raise FileExistsError(msg)

    root_resolved = output_path.resolve()
    for validated, _ in validated_entries:
        cursor = output_path
        for part in validated.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                msg = f"Refusing to follow symlink inside export directory: {cursor}"
                raise ValueError(msg)
        dest = output_path.joinpath(*validated.parts)
        if not dest.resolve().is_relative_to(root_resolved):
            msg = f"Export path resolves outside target directory: {validated.as_posix()!r}"
            raise ValueError(msg)

    output_path.mkdir(parents=True, exist_ok=True)
    root_resolved = output_path.resolve()
    for validated, content in validated_entries:
        dest = output_path.joinpath(*validated.parts)
        if not dest.resolve().is_relative_to(root_resolved):
            msg = f"Export path resolves outside target directory: {validated.as_posix()!r}"
            raise ValueError(msg)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return root_resolved


def _write_aistudio_files(
    output_path: "Path",
    files: "Mapping[str, str]",
    *,
    output_format: "Literal['dir', 'zip']",
    overwrite: "bool",
) -> "Path":
    """Validate target filesystem invariants and write rendered project files safely."""
    validated_entries: list[tuple[PurePosixPath, str]] = [
        (_validate_relative_export_path(rel_path), content) for rel_path, content in sorted(files.items())
    ]
    if output_format == "zip":
        return _write_aistudio_zip(output_path, validated_entries, overwrite=overwrite)
    return _write_aistudio_dir(output_path, validated_entries, overwrite=overwrite)


def export_aistudio_project(
    app_or_plugin: "Litestar | LitestarMCP | MCP",
    output_path: "str | Path",
    *,
    output_format: "Literal['auto', 'dir', 'zip']" = "auto",
    config: "AIStudioExportConfig | None" = None,
    overwrite: "bool" = False,
) -> "AIStudioExportResult":
    """Inspect a Litestar MCP application and export a Google AI Studio Build project.

    Args:
        app_or_plugin: Target `Litestar` application, `LitestarMCP` plugin, or standalone `MCP` wrapper.
        output_path: Destination directory path or `.zip` archive path.
        output_format: Export target format (`"auto"` infers `"zip"` from `.zip` suffix, else `"dir"`).
        config: Optional `AIStudioExportConfig` customization overrides.
        overwrite: Whether to overwrite an existing `.zip` file or non-empty target directory.

    Returns:
        `AIStudioExportResult` summarizing written paths and catalog counts.

    Raises:
        ValueError: When `output_format` is invalid, any file path fails traversal validation, or a symlink is encountered.
        FileExistsError: When the target file or non-empty directory already exists and `overwrite=False`.
        IsADirectoryError: When exporting a ZIP archive to an existing directory path.
    """
    if output_format not in {"auto", "dir", "zip"}:
        msg = f"Unsupported output_format {output_format!r}; expected 'auto', 'dir', or 'zip'"  # type: ignore[unreachable]
        raise ValueError(msg)

    spec = inspect_app_for_aistudio(app_or_plugin, config=config)
    files = render_aistudio_files(spec, extra_files=config.extra_files if config is not None else None)
    target_path = Path(output_path)
    resolved_format: Literal["dir", "zip"] = (
        "zip" if output_format == "zip" or (output_format == "auto" and target_path.suffix.lower() == ".zip") else "dir"
    )
    written_path = _write_aistudio_files(target_path, files, output_format=resolved_format, overwrite=overwrite)
    return AIStudioExportResult(
        output_path=written_path,
        output_format=resolved_format,
        files_written=tuple(files.keys()),
        tool_count=len(spec.tools),
        resource_count=len(spec.resources),
        prompt_count=len(spec.prompts),
        skill_count=len(spec.skills),
        surface_count=len(spec.surfaces),
    )

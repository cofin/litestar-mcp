"""Offline capability and primitive introspection command (`litestar mcp inspect`)."""

import asyncio
import inspect
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

import msgspec

from litestar_mcp._cli_compat import Table, create_console, load_click_module
from litestar_mcp.core.serialization import encode_json, format_json
from litestar_mcp.mcp.elicitation import extract_elicitation_specs
from litestar_mcp.mcp.registry import render_prompt_entry, should_include_prompt
from litestar_mcp.mcp.service import MCPHandlerService, MCPRequestContext, _resource_mime_type, _resource_uri
from litestar_mcp.utils import (
    get_handler_function,
    get_mcp_metadata,
    handler_tags,
    normalize_task_support,
    should_include_handler,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import click
    from litestar import Litestar
    from litestar.handlers import BaseRouteHandler

    from litestar_mcp.mcp.config import MCPConfig, MCPOptKeys
    from litestar_mcp.mcp.plugin import LitestarMCP
    from litestar_mcp.mcp.skills import Skill
else:
    click = load_click_module()

__all__ = (
    "InspectCompletionSummary",
    "InspectPromptSummary",
    "InspectReport",
    "InspectResourceSummary",
    "InspectSkillSummary",
    "InspectToolSummary",
    "build_inspect_report",
    "build_inspect_report_async",
    "build_inspector_launch_argv",
    "inspect_command",
    "render_inspect_json",
    "render_inspect_text",
    "resolve_inspector_base_argv",
    "run_inspector",
)


class InspectToolSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Summary of one advertised MCP tool discovered on the application."""

    name: str
    """Unique MCP tool name."""
    description: str
    """Rendered LLM-facing tool description."""
    required_arguments: tuple[str, ...] = ()
    """Required input parameter names from the tool `inputSchema`."""
    task_support: str = "forbidden"
    """Normalized MCP task execution mode (`"forbidden"`, `"optional"`, or `"required"`)."""
    has_output_schema: bool = False
    """Whether the tool advertises an explicit or inferred `outputSchema`."""
    elicitation_parameters: tuple[str, ...] = ()
    """Python parameter names annotated with declarative `Elicit` or `Resolve`."""


class InspectResourceSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Summary of one advertised static MCP resource or RFC 6570 URI template."""

    name: str
    """Unique resource or resource template name."""
    uri: str
    """Concrete resource URI or RFC 6570 URI template string."""
    mime_type: str
    """Resolved MIME type advertised for reads."""
    is_template: bool = False
    """Whether `uri` represents an RFC 6570 resource URI template."""


class InspectPromptSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Summary of one advertised MCP prompt across handlers, standalone callables, and skills."""

    name: str
    """Unique prompt name."""
    description: str
    """Rendered prompt description."""
    arguments: tuple[str, ...] = ()
    """Declared prompt argument names."""
    source: Literal["handler", "standalone", "skill"]
    """Origin of the prompt registration (`"handler"`, `"standalone"`, or `"skill"`)."""


class InspectSkillSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Summary of one visible skill exposed by the configured `SkillCatalog`."""

    name: str
    """Unique skill identifier."""
    description: str
    """Human-readable skill summary from `SKILL.md` frontmatter."""
    tags: tuple[str, ...] = ()
    """Tags attached to the skill for discovery and filtering."""
    file_count: int = 0
    """Total number of files in the skill manifest."""


class InspectCompletionSummary(msgspec.Struct, frozen=True, kw_only=True):
    """Summary of one registered `completion/complete` handler scope."""

    ref_type: str
    """Completion target reference kind (`"ref/prompt"`, `"ref/resource"`, or `"*"`)."""
    target: str
    """Prompt name, resource template URI, or `"*"` wildcard."""
    argument: str
    """Target argument name or `"*"` wildcard."""


class InspectReport(msgspec.Struct, frozen=True, kw_only=True):
    """Offline introspection snapshot of a Litestar MCP server's capabilities and primitives."""

    server_name: str
    """Advertised MCP server name."""
    server_version: str
    """Advertised MCP server version."""
    base_path: str
    """Mounted MCP HTTP base path."""
    supported_versions: tuple[str, ...]
    """Supported MCP protocol versions advertised by discovery."""
    capabilities_2026: dict[str, Any]
    """Server capabilities dictionary negotiated for MCP `2026-07-28`."""
    capabilities_2025: dict[str, Any]
    """Server capabilities dictionary negotiated for MCP `2025-11-25`."""
    tools: tuple[InspectToolSummary, ...] = ()
    """Visible MCP tools sorted by name."""
    resources: tuple[InspectResourceSummary, ...] = ()
    """Visible static resources and URI templates sorted by name."""
    prompts: tuple[InspectPromptSummary, ...] = ()
    """Visible prompts sorted by name."""
    skills: tuple[InspectSkillSummary, ...] = ()
    """Visible skills sorted by name."""
    completions: tuple[InspectCompletionSummary, ...] = ()
    """Registered completion scopes sorted by `(ref_type, target, argument)`."""


def _resolve_tool_task_support(
    handler: "BaseRouteHandler", metadata: "Mapping[str, Any]", opt_keys: "MCPOptKeys"
) -> "str":
    raw_meta = metadata.get("task_support") if metadata.get("task_support") is not None else metadata.get("task")
    if raw_meta is not None:
        return normalize_task_support(raw_meta) or "forbidden"
    handler_opt = getattr(handler, "opt", None) or {}
    raw_opt = handler_opt.get(opt_keys.task) if opt_keys.task in handler_opt else handler_opt.get(opt_keys.task_support)
    return normalize_task_support(raw_opt) or "forbidden"


def _resolve_elicitation_callable(handler: "BaseRouteHandler", fn: "Callable[..., Any]") -> "Callable[..., Any]":
    handler_opt = getattr(handler, "opt", None) or {}
    tool_instance = handler_opt.get("_mcp_tool_instance")
    tool_fn = getattr(tool_instance, "fn", None) if tool_instance is not None else None
    if callable(tool_fn):
        return cast("Callable[..., Any]", tool_fn)
    if handler_opt.get("_mcp_synthesized_tool"):
        return cast("Callable[..., Any]", inspect.unwrap(fn))
    return fn


def _openapi_resource_enabled(app: "Litestar", config: "MCPConfig") -> "bool":
    return getattr(app, "openapi_config", None) is not None and not (
        config.exclude_operations and "openapi" in config.exclude_operations
    )


def _collect_tool_summaries(plugin: "LitestarMCP", service: "MCPHandlerService") -> "tuple[InspectToolSummary, ...]":
    summaries: list[InspectToolSummary] = []
    for entry in sorted(service.build_tool_entries(), key=lambda item: str(item["name"])):
        name = str(entry["name"])
        input_schema = entry.get("inputSchema")
        raw_required = input_schema.get("required") if isinstance(input_schema, Mapping) else None
        required_arguments = (
            tuple(str(item) for item in raw_required)
            if isinstance(raw_required, Sequence) and not isinstance(raw_required, (str, bytes))
            else ()
        )
        task_support = "forbidden"
        elicitation_parameters: tuple[str, ...] = ()
        handler = plugin.discovered_tools.get(name)
        if handler is not None:
            fn = get_handler_function(handler)
            metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
            task_support = _resolve_tool_task_support(handler, metadata, plugin.config.opt_keys)
            elicitation_fn = _resolve_elicitation_callable(handler, fn)
            elicitation_parameters = tuple(spec.python_name for spec in extract_elicitation_specs(elicitation_fn))
        summaries.append(
            InspectToolSummary(
                name=name,
                description=str(entry.get("description") or ""),
                required_arguments=required_arguments,
                task_support=task_support,
                has_output_schema=isinstance(entry.get("outputSchema"), Mapping),
                elicitation_parameters=elicitation_parameters,
            )
        )
    return tuple(summaries)


def _collect_resource_summaries(app: "Litestar", plugin: "LitestarMCP") -> "tuple[InspectResourceSummary, ...]":
    summaries: list[InspectResourceSummary] = []
    if _openapi_resource_enabled(app, plugin.config):
        summaries.append(
            InspectResourceSummary(
                name="openapi", uri="litestar://openapi", mime_type="application/json", is_template=False
            )
        )
    for name, handler in plugin.discovered_resources.items():
        if not should_include_handler(name, handler_tags(handler), plugin.config):
            continue
        uri = _resource_uri(name, handler, plugin.config)
        summaries.append(
            InspectResourceSummary(
                name=name, uri=uri, mime_type=_resource_mime_type(handler, plugin.config, uri=uri), is_template=False
            )
        )
    for entry in plugin.registry.templates.values():
        if not should_include_handler(entry.name, handler_tags(entry.handler), plugin.config):
            continue
        summaries.append(
            InspectResourceSummary(
                name=entry.name,
                uri=entry.template,
                mime_type=_resource_mime_type(entry.handler, plugin.config, uri=entry.template),
                is_template=True,
            )
        )
    summaries.sort(key=lambda item: (item.name, item.uri, item.is_template))
    return tuple(summaries)


async def _collect_visible_skills(plugin: "LitestarMCP") -> "list[Skill]":
    if plugin.skill_catalog is None:
        return []
    skills = await plugin.skill_catalog.list_skills()
    visible = [skill for skill in skills if should_include_handler(skill.name, set(skill.tags), plugin.config)]
    visible.sort(key=lambda item: item.name)
    return visible


def _collect_prompt_summaries(
    plugin: "LitestarMCP", visible_skills: "Sequence[Skill]"
) -> "tuple[InspectPromptSummary, ...]":
    summaries: list[InspectPromptSummary] = []
    for registration in plugin.discovered_prompts.values():
        if not should_include_prompt(registration, plugin.config):
            continue
        rendered = render_prompt_entry(registration, plugin.config)
        raw_args = rendered.get("arguments")
        arguments = (
            tuple(str(arg["name"]) for arg in raw_args if isinstance(arg, Mapping) and "name" in arg)
            if isinstance(raw_args, list)
            else ()
        )
        source: Literal["handler", "standalone", "skill"] = (
            "handler" if registration.handler is not None else "standalone"
        )
        summaries.append(
            InspectPromptSummary(
                name=registration.name,
                description=str(rendered.get("description") or ""),
                arguments=arguments,
                source=source,
            )
        )
    if plugin.skill_catalog is not None and plugin.skill_catalog.expose_as_prompts:
        for skill in visible_skills:
            if skill.name in plugin.discovered_prompts:
                continue
            summaries.append(
                InspectPromptSummary(name=skill.name, description=skill.description, arguments=(), source="skill")
            )
    summaries.sort(key=lambda item: (item.name, item.source))
    return tuple(summaries)


def _collect_completion_summaries(plugin: "LitestarMCP") -> "tuple[InspectCompletionSummary, ...]":
    summaries = [
        InspectCompletionSummary(
            ref_type=registration.ref_type or "*",
            target=registration.target or "*",
            argument=registration.argument_name or "*",
        )
        for registration in plugin.registry.completions.entries
    ]
    summaries.sort(key=lambda item: (item.ref_type, item.target, item.argument))
    return tuple(summaries)


async def build_inspect_report_async(app: "Litestar", plugin: "LitestarMCP") -> "InspectReport":
    """Introspect a Litestar MCP application offline and build an `InspectReport`.

    Args:
        app: Initialized Litestar application instance.
        plugin: `LitestarMCP` plugin registered on `app`.

    Returns:
        Frozen `InspectReport` containing dual-era capabilities and visible primitives.
    """
    service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
        task_store=plugin.task_store,
        skill_catalog=plugin.skill_catalog,
    )
    context = MCPRequestContext(client_id="inspect", owner_id=None)
    discovery = await service.server_discover({}, context)
    init_2025 = await service.initialize({"protocolVersion": "2025-11-25"}, context)
    server_info = init_2025.get("serverInfo", {})

    visible_skills = await _collect_visible_skills(plugin)
    skill_summaries = tuple(
        InspectSkillSummary(
            name=skill.name, description=skill.description, tags=tuple(skill.tags), file_count=len(skill.files)
        )
        for skill in visible_skills
    )

    return InspectReport(
        server_name=str(server_info.get("name") or "Litestar MCP Server"),
        server_version=str(server_info.get("version") or "1.0.0"),
        base_path=plugin.config.base_path,
        supported_versions=tuple(str(version) for version in discovery.get("supportedVersions", ())),
        capabilities_2026=dict(discovery.get("capabilities", {})),
        capabilities_2025=dict(init_2025.get("capabilities", {})),
        tools=_collect_tool_summaries(plugin, service),
        resources=_collect_resource_summaries(app, plugin),
        prompts=_collect_prompt_summaries(plugin, visible_skills),
        skills=skill_summaries,
        completions=_collect_completion_summaries(plugin),
    )


def build_inspect_report(app: "Litestar", plugin: "LitestarMCP") -> "InspectReport":
    """Synchronously build an `InspectReport` for an initialized Litestar MCP application.

    Args:
        app: Initialized Litestar application instance.
        plugin: `LitestarMCP` plugin registered on `app`.

    Returns:
        Frozen `InspectReport` containing dual-era capabilities and visible primitives.
    """
    return asyncio.run(build_inspect_report_async(app, plugin))


def render_inspect_json(report: "InspectReport", *, indent: "int" = 2) -> "str":
    """Render an `InspectReport` as formatted JSON text.

    Args:
        report: Introspection report to serialize.
        indent: Number of spaces used for JSON indentation.

    Returns:
        Pretty-printed JSON string.
    """
    return format_json(msgspec.to_builtins(report), indent=indent)


def _first_line(text: "str") -> "str":
    stripped = text.strip()
    return stripped.splitlines()[0].strip() if stripped else ""


_NO_WRAP_COLUMNS = frozenset({
    "Argument",
    "Capability",
    "Files",
    "Name",
    "Output Schema",
    "Property",
    "Ref Type",
    "Source",
    "Target",
    "Task Support",
    "Template",
    "URI",
})


def _print_table(console: "Any", title: "str", columns: "Sequence[str]", rows: "Sequence[tuple[str, ...]]") -> "None":
    table = Table(title=title)
    for index, header in enumerate(columns):
        table.add_column(header, style="bold" if index == 0 else None, no_wrap=header in _NO_WRAP_COLUMNS)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def _cap_cell(caps: "Mapping[str, Any]", key: "str") -> "str":
    return encode_json(caps[key]).decode("utf-8") if key in caps else "-"


def render_inspect_text(report: "InspectReport", console: "Any") -> "None":
    """Print summary tables for an `InspectReport` to `console`.

    Args:
        report: Introspection report to display.
        console: Target console supporting `.print(...)`.
    """
    cap_keys = sorted(set(report.capabilities_2026) | set(report.capabilities_2025))
    _print_table(
        console,
        "Server Info",
        ("Property", "Value"),
        [
            ("Name", report.server_name),
            ("Version", report.server_version),
            ("Base Path", report.base_path),
            ("Supported Versions", ", ".join(report.supported_versions) or "-"),
        ],
    )
    _print_table(
        console,
        "Capabilities",
        ("Capability", "2026-07-28", "2025-11-25"),
        [(k, _cap_cell(report.capabilities_2026, k), _cap_cell(report.capabilities_2025, k)) for k in cap_keys],
    )
    _print_table(
        console,
        f"Tools ({len(report.tools)})",
        ("Name", "Required Args", "Task Support", "Output Schema", "Elicitation", "Description"),
        [
            (
                t.name,
                ", ".join(t.required_arguments) or "-",
                t.task_support,
                "yes" if t.has_output_schema else "no",
                ", ".join(t.elicitation_parameters) or "-",
                _first_line(t.description) or "-",
            )
            for t in report.tools
        ],
    )
    _print_table(
        console,
        f"Resources ({len(report.resources)})",
        ("Name", "URI", "MIME Type", "Template"),
        [(r.name, r.uri, r.mime_type, "yes" if r.is_template else "no") for r in report.resources],
    )
    _print_table(
        console,
        f"Prompts ({len(report.prompts)})",
        ("Name", "Source", "Arguments", "Description"),
        [(p.name, p.source, ", ".join(p.arguments) or "-", _first_line(p.description) or "-") for p in report.prompts],
    )
    _print_table(
        console,
        f"Skills ({len(report.skills)})",
        ("Name", "Tags", "Files", "Description"),
        [
            (s.name, ", ".join(s.tags) or "-", str(s.file_count), _first_line(s.description) or "-")
            for s in report.skills
        ],
    )
    _print_table(
        console,
        f"Completions ({len(report.completions)})",
        ("Ref Type", "Target", "Argument"),
        [(c.ref_type, c.target, c.argument) for c in report.completions],
    )


def resolve_inspector_base_argv(inspector_command: "str | None" = None) -> "tuple[str, ...]":
    """Resolve the base argument vector for launching the MCP Inspector.

    Args:
        inspector_command: Optional override command replacing `npx --yes @modelcontextprotocol/inspector`.

    Returns:
        Immutable tuple of command-line arguments suitable for `subprocess.run(..., shell=False)`.

    Raises:
        ValueError: If `inspector_command` is provided but empty after splitting.
        RuntimeError: If `inspector_command` is omitted and `npx` is not found on `PATH`.
    """
    if inspector_command is not None:
        parsed = shlex.split(inspector_command)
        if not parsed:
            msg = "--inspector-command cannot be empty."
            raise ValueError(msg)
        return tuple(parsed)
    npx_path = shutil.which("npx")
    if npx_path is None:
        msg = "Could not find 'npx' on PATH. Install Node.js or pass --inspector-command to launch the MCP Inspector."
        raise RuntimeError(msg)
    return (npx_path, "--yes", "@modelcontextprotocol/inspector")


def build_inspector_launch_argv(
    *, app_path: "str | None", endpoint: "str | None" = None, inspector_command: "str | None" = None
) -> "tuple[str, ...]":
    """Build an explicit argument vector for launching the MCP Inspector without a shell.

    Args:
        app_path: Target Litestar application import path (`module:app`) for stdio mode.
        endpoint: Optional running Streamable HTTP MCP endpoint URL.
        inspector_command: Optional override command replacing `npx --yes @modelcontextprotocol/inspector`.

    Returns:
        Immutable tuple of command-line arguments suitable for `subprocess.run(..., shell=False)`.

    Raises:
        ValueError: If `inspector_command` or `endpoint` is blank, or `app_path` is missing without `endpoint`.
        RuntimeError: If `inspector_command` is omitted and `npx` is not found on `PATH`.
    """
    base_argv = resolve_inspector_base_argv(inspector_command)

    if endpoint is not None:
        cleaned_endpoint = endpoint.strip()
        if not cleaned_endpoint:
            msg = "--endpoint cannot be empty."
            raise ValueError(msg)
        return (*base_argv, cleaned_endpoint)

    cleaned_app_path = app_path.strip() if isinstance(app_path, str) else ""
    if not cleaned_app_path:
        msg = "Application path is required to launch the MCP Inspector in stdio mode; pass --app module:app or --endpoint."
        raise ValueError(msg)
    return (*base_argv, sys.executable, "-m", "litestar", "--app", cleaned_app_path, "mcp", "stdio")


def run_inspector(argv: "Sequence[str]", *, run_process: "Callable[..., Any] | None" = None) -> "int":
    """Execute the MCP Inspector subprocess with an explicit argument vector.

    Args:
        argv: Command-line argument vector produced by `build_inspector_launch_argv`.
        run_process: Optional subprocess runner callable (defaults to `subprocess.run`, never `shell=True`).

    Returns:
        Subprocess exit code, or `0` when interrupted by `KeyboardInterrupt`.
    """
    launcher = run_process if run_process is not None else subprocess.run
    try:
        completed = launcher(list(argv), check=False)
    except KeyboardInterrupt:
        return 0
    return int(completed.returncode)


@click.command(name="inspect")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the inspection report as JSON.")
@click.option("--indent", type=int, default=2, show_default=True, help="Number of spaces for JSON indentation.")
@click.option(
    "--launch-inspector",
    is_flag=True,
    default=False,
    help="Launch the interactive MCP Inspector against --endpoint or this app via stdio.",
)
@click.option("--endpoint", default=None, help="Target Streamable HTTP MCP endpoint URL for --launch-inspector.")
@click.option("--inspector-command", default=None, help="Override command used to launch the MCP Inspector.")
@click.pass_context
def inspect_command(
    ctx: "click.Context",
    as_json: "bool",
    indent: "int",
    launch_inspector: "bool",
    endpoint: "str | None",
    inspector_command: "str | None",
) -> "None":
    """Inspect MCP server capabilities, tools, resources, prompts, skills, and completions."""
    from litestar_mcp.mcp.cli import _get_ctx_app, _get_ctx_env, _get_ctx_plugin

    if as_json and launch_inspector:
        msg = "--json and --launch-inspector cannot be used together."
        raise click.UsageError(msg)

    if launch_inspector:
        env = _get_ctx_env(ctx)
        raw_app_path = getattr(env, "app_path", None) if env is not None else None
        app_path = raw_app_path if isinstance(raw_app_path, str) else None
        try:
            argv = build_inspector_launch_argv(
                app_path=app_path, endpoint=endpoint, inspector_command=inspector_command
            )
        except (ValueError, RuntimeError) as exc:
            raise click.ClickException(str(exc)) from exc
        try:
            exit_code = run_inspector(argv)
        except OSError as exc:
            raise click.ClickException(str(exc)) from exc
        if exit_code != 0:
            ctx.exit(exit_code)
        return

    try:
        app = _get_ctx_app(ctx)
        plugin = _get_ctx_plugin(ctx)
        report = build_inspect_report(app, plugin)
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(render_inspect_json(report, indent=indent))
        return

    render_inspect_text(report, create_console())

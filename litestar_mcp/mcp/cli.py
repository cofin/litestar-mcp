"""CLI commands for MCP plugin integration."""

import asyncio
import contextlib
import importlib
import inspect
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, get_args

from anyio.abc import ByteSendStream
from anyio.to_thread import run_sync as run_sync_in_worker_thread
from litestar.exceptions import SerializationException

from litestar_mcp._cli_compat import (
    Text,
    create_console,
    echo,
    echo_error,
    echo_json,
    load_click_core,
    load_click_module,
    load_litestar_cli_primitives,
)
from litestar_mcp._compat import RESERVED_KWARGS, resolve_handler_dependencies
from litestar_mcp.core.serialization import decode_json, format_json
from litestar_mcp.mcp import bridge as bridge_transport
from litestar_mcp.mcp import stdio as stdio_transport
from litestar_mcp.mcp.bridge import BEARER_TOKEN_PREFIX, DEFAULT_AUTH_HEADER_NAME
from litestar_mcp.mcp.executor import NotCallableInCLIContextError, execute_tool
from litestar_mcp.mcp.service import MCPHandlerService, _validate_tool_arguments
from litestar_mcp.mcp.validator import MAX_MCP_TOOL_NAME_LENGTH, validate_mcp_readiness
from litestar_mcp.utils import (
    get_handler_function,
    handler_tags,
    render_description,
    should_include_handler,
    validate_tool_descriptions,
)
from litestar_mcp.utils.handler_signature import (
    _unwrap_annotated,
    advertise_parameter,
    get_typed_tool_parameters,
    iter_dependency_input_parameters,
)

if TYPE_CHECKING:
    import click
    from litestar import Litestar
    from litestar.cli._utils import LitestarEnv, LitestarGroup
    from litestar.handlers import BaseRouteHandler

    from litestar_mcp.cli.dev import dev_command
    from litestar_mcp.cli.inspect import inspect_command
    from litestar_mcp.cli.install import install_command
    from litestar_mcp.mcp.bridge import TokenProvider
    from litestar_mcp.mcp.plugin import LitestarMCP
    from litestar_mcp.mcp.validator import ReadinessReport
    from litestar_mcp.utils.handler_signature import AdvertisedHandlerParameter
else:
    click = load_click_module()
    LitestarGroup = load_litestar_cli_primitives().group

ParameterSource, ClickExit = load_click_core()

__all__ = (
    "ToolExecutor",
    "dev_command",
    "export_aistudio",
    "export_tool_spec",
    "get_mcp_plugin",
    "inspect_command",
    "install_command",
    "list_resources",
    "list_skills",
    "list_tools",
    "mcp_group",
    "validate_command",
)

_EntryT = TypeVar("_EntryT")
_BEARER_CMD_TIMEOUT_SECONDS = 30.0


def get_mcp_plugin(app: "Litestar") -> "LitestarMCP":
    """Retrieve the MCP plugin from the Litestar application's plugins.

    This function imports ``LitestarMCP`` locally to break circular dependency
    with ``litestar_mcp.mcp.plugin`` during CLI/command setup.

    Args:
        app: The Litestar application

    Returns:
        The MCP plugin

    Raises:
        RuntimeError: If the MCP plugin is not found
    """
    from litestar_mcp.mcp.plugin import LitestarMCP

    with contextlib.suppress(KeyError):
        return app.plugins.get(LitestarMCP)
    msg = "Failed to initialize MCP commands. The required LitestarMCP plugin is missing."
    raise RuntimeError(msg)  # pragma: no cover


class ToolExecutor(click.MultiCommand):  # type: ignore[valid-type,misc,unused-ignore]  # pragma: no cover
    """A dynamic click MultiCommand to run discovered MCP tools."""

    def __init__(self, **attrs: "Any") -> "None":  # pragma: no cover
        """Initialize the tool executor."""
        super().__init__(**attrs)
        self._console = create_console()
        self._err_console = create_console(stderr=True)

    def list_commands(self, ctx: "click.Context") -> "list[str]":  # pragma: no cover
        """List the names of all discovered tools and resources."""
        try:
            plugin = _get_ctx_plugin(ctx)
            all_commands = set(_filter_entries(plugin.discovered_tools, plugin).keys()) | set(
                _filter_entries(plugin.discovered_resources, plugin).keys()
            )
            return sorted(all_commands)
        except RuntimeError:
            return []

    def get_command(self, ctx: "click.Context", cmd_name: "str") -> "click.Command | None":  # pragma: no cover
        """Create a click.Command for a specific tool or resource by its name."""
        try:
            plugin = _get_ctx_plugin(ctx)
        except RuntimeError:
            return None

        tools = _filter_entries(plugin.discovered_tools, plugin)
        resources = _filter_entries(plugin.discovered_resources, plugin)
        handler = tools.get(cmd_name) or resources.get(cmd_name)
        if not handler:
            return None
        kind: Literal["tool", "resource"] = "tool" if cmd_name in tools else "resource"
        fn = get_handler_function(handler)

        typed_parameters = get_typed_tool_parameters(handler)
        params = _build_cli_options(handler, fn, typed_parameters)

        @click.pass_context
        def callback(ctx: "click.Context", /, **kwargs: "Any") -> "None":
            """The actual command callback that executes the tool."""
            app = _get_ctx_app(ctx)
            if typed_parameters is not None:
                kwargs = {
                    key: value
                    for key, value in kwargs.items()
                    if ctx.get_parameter_source(key) != ParameterSource.DEFAULT
                }
            parsed_kwargs = _parse_cli_kwargs(kwargs, typed_parameters)
            if typed_parameters is not None and (errors := _validate_tool_arguments(handler, parsed_kwargs)):
                _display_result(self._console, {"error": "Invalid tool arguments", "errors": errors})
                ctx.exit(1)

            async def _run_in_lifespan() -> "Any":
                async with app.lifespan():
                    return await execute_tool(handler, app, parsed_kwargs)

            try:
                result = asyncio.run(_run_in_lifespan())
                _display_result(self._console, result)
            except (NotCallableInCLIContextError, ValueError) as e:
                echo_error(
                    f"[bold red]Error executing tool '{cmd_name}':[/bold red]", str(e), console=self._err_console
                )
                ctx.exit(1)
            except Exception as e:  # noqa: BLE001
                echo_error(
                    f"[bold red]Unexpected error executing tool '{cmd_name}':[/bold red]",
                    str(e),
                    console=self._err_console,
                )
                ctx.exit(1)

        fn_doc = render_description(
            handler,
            fn,
            kind=kind,
            fallback_name=cmd_name,
            structured=False,
            opt_keys=plugin.config.opt_keys,
        )

        return click.Command(
            cmd_name,
            params=cast("list[click.Parameter]", params),
            callback=callback,
            help=fn_doc,
            short_help=f"Execute the '{cmd_name}' tool.",
        )


_LAZY_SUBCOMMANDS: dict[str, tuple[str, str]] = {
    "dev": ("litestar_mcp.cli.dev", "dev_command"),
    "inspect": ("litestar_mcp.cli.inspect", "inspect_command"),
    "install": ("litestar_mcp.cli.install", "install_command"),
}

_LAZY_CLI_EXPORTS: dict[str, tuple[str, str]] = {
    "dev_command": ("litestar_mcp.cli.dev", "dev_command"),
    "inspect_command": ("litestar_mcp.cli.inspect", "inspect_command"),
    "install_command": ("litestar_mcp.cli.install", "install_command"),
}


def _already_receives_click_context(callback: "Any") -> "bool":
    if callback is None or not hasattr(callback, "__wrapped__"):
        return False
    direct_params = inspect.signature(callback, follow_wrapped=False).parameters
    wrapped_params = inspect.signature(callback).parameters
    return "ctx" in wrapped_params and "ctx" not in direct_params


class _LazyMCPGroup(LitestarGroup):
    """LitestarGroup subclass that resolves CLI subcommands on demand."""

    def __init__(
        self,
        name: "str | None" = None,
        commands: "Any" = None,
        **attrs: "Any",
    ) -> "None":
        self._lazy_subcommands: dict[str, tuple[str, str]] = {}
        self._loading_lazy: bool = False
        self._commands: MutableMapping[str, Any] = {}
        super().__init__(name=name, commands=commands, **attrs)
        self._lazy_subcommands = dict(_LAZY_SUBCOMMANDS)

    @property
    def commands(self) -> "MutableMapping[str, Any]":
        if not self._loading_lazy and self._lazy_subcommands:
            for cmd_name in list(self._lazy_subcommands):
                self._load_lazy_command(cmd_name)
        return self._commands

    @commands.setter
    def commands(self, value: "MutableMapping[str, Any]") -> "None":
        self._commands = value

    def _load_lazy_command(self, cmd_name: "str") -> "None":
        target = self._lazy_subcommands.pop(cmd_name, None)
        if target is None:
            return
        module_path, attr_name = target
        module = importlib.import_module(module_path)
        cmd = getattr(module, attr_name)
        self.add_command(cmd, name=cmd_name)

    def add_command(
        self,
        cmd: "Any",
        name: "str | None" = None,
        aliases: "Any" = None,
        panel: "Any" = None,
    ) -> "None":
        del aliases, panel
        resolved_name = name or cmd.name
        if resolved_name:
            self._lazy_subcommands.pop(resolved_name, None)
        prev_loading = self._loading_lazy
        self._loading_lazy = True
        try:
            if _already_receives_click_context(cmd.callback):
                click.Group.add_command(self, cmd, name=name)
            else:
                super().add_command(cmd, name=name)
        finally:
            self._loading_lazy = prev_loading

    def list_commands(self, ctx: "click.Context") -> "list[str]":
        return sorted({*self._commands, *self._lazy_subcommands})

    def get_command(self, ctx: "click.Context", cmd_name: "str") -> "click.Command | None":
        if cmd_name in self._lazy_subcommands:
            self._load_lazy_command(cmd_name)
        return super().get_command(ctx, cmd_name)


@click.group(cls=_LazyMCPGroup, name="mcp")
def mcp_group(ctx: "click.Context | None" = None, app: "Litestar | None" = None) -> "None":
    """Manage MCP tools and resources."""
    if ctx is None:
        ctx = click.get_current_context()
    app = app or _get_ctx_app(ctx)
    ctx.meta["mcp_plugin"] = get_mcp_plugin(app)


@mcp_group.command(name="list-tools")  # type: ignore[untyped-decorator]
def list_tools(app: "Litestar") -> "None":
    """List all available MCP tools."""
    plugin = get_mcp_plugin(app)
    console = create_console()
    tools = _filter_entries(plugin.discovered_tools, plugin)

    if not tools:  # pragma: no cover
        console.print("[yellow]No MCP tools discovered.[/yellow]")
        return

    console.print(f"[bold green]Discovered {len(tools)} tools:[/bold green]")
    for name in sorted(tools.keys()):
        handler = tools[name]
        fn = get_handler_function(handler)
        description = render_description(
            handler,
            fn,
            kind="tool",
            fallback_name=name,
            structured=False,
            opt_keys=plugin.config.opt_keys,
        )
        first_line = description.split("\n")[0].strip()
        console.print(f"- [bold]{name}[/bold]: {first_line}")


@mcp_group.command(name="list-resources")  # type: ignore[untyped-decorator]
def list_resources(app: "Litestar") -> "None":
    """List all available MCP resources."""
    plugin = get_mcp_plugin(app)
    console = create_console()
    resources = _filter_entries(plugin.discovered_resources, plugin)
    templates = _filter_entries(plugin.registry.templates, plugin, get_handler=lambda entry: entry.handler)
    combined: dict[str, tuple[Any, str | None]] = {name: (handler, None) for name, handler in resources.items()}
    for name, template_entry in templates.items():
        combined.setdefault(name, (template_entry.handler, template_entry.template))

    if not combined:  # pragma: no cover
        console.print("[yellow]No MCP resources discovered.[/yellow]")
        return

    console.print(f"[bold green]Discovered {len(combined)} resources:[/bold green]")
    for name in sorted(combined.keys()):
        handler, template_uri = combined[name]
        fn = get_handler_function(handler)
        description = render_description(
            handler,
            fn,
            kind="resource",
            fallback_name=name,
            structured=False,
            opt_keys=plugin.config.opt_keys,
        )
        first_line = description.split("\n")[0].strip()
        suffix = f" ({template_uri})" if template_uri is not None else ""
        console.print(f"- [bold]{name}[/bold]{suffix}: {first_line}")


@mcp_group.command(name="list-skills")  # type: ignore[untyped-decorator]
@click.option("--tag", "tags", multiple=True, help="Filter skills by tag.")
@click.option("--query", default=None, help="Filter skills by substring query.")
def list_skills(
    ctx: "click.Context",
    tags: "tuple[str, ...]",
    query: "str | None",
) -> "None":
    """List all available MCP skills."""
    plugin = _get_ctx_plugin(ctx)
    console = create_console()
    if plugin.skill_catalog is None:
        console.print("[yellow]No MCP skills configured.[/yellow]")
        return

    skills = asyncio.run(plugin.skill_catalog.list_skills(tags=tags or None, query=query))
    visible_skills = [skill for skill in skills if should_include_handler(skill.name, set(skill.tags), plugin.config)]
    if not visible_skills:
        console.print("[yellow]No MCP skills discovered.[/yellow]")
        return

    console.print(f"[bold green]Discovered {len(visible_skills)} skills:[/bold green]")
    for skill in visible_skills:
        first_line = skill.description.strip().splitlines()[0].strip() if skill.description.strip() else ""
        suffix = f" ({', '.join(skill.tags)})" if skill.tags else ""
        console.print(f"- [bold]{skill.name}[/bold]: {first_line}{suffix}")


mcp_group.add_command(ToolExecutor(name="run", help="Run a discovered MCP tool by name."))  # pragma: no cover


@mcp_group.command(name="export-tool-spec")  # type: ignore[untyped-decorator]
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(dir_okay=False, writable=True),
    default=None,
    help="Write the exported tool specification JSON to this file instead of stdout.",
)
@click.option(
    "--indent",
    type=int,
    default=2,
    show_default=True,
    help="Number of spaces for JSON indentation.",
)
@click.option(
    "--strict-bounds/--no-strict-bounds",
    default=False,
    help="Validate tool, parameter, and output field description lengths against bounds.",
)
def export_tool_spec(
    ctx: "click.Context",
    output_path: "str | None",
    indent: "int",
    strict_bounds: "bool",
) -> "None":
    """Export the MCP tools/list specification as formatted JSON."""
    app = _get_ctx_app(ctx)
    plugin = _get_ctx_plugin(ctx)
    service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
    )
    tools = service.build_tool_entries()

    cfg = plugin.config
    has_configured_bounds = (
        cfg.max_tool_description_length is not None
        or cfg.max_param_description_length is not None
        or cfg.max_output_field_description_length is not None
    )
    if strict_bounds or has_configured_bounds:
        max_tool = (
            cfg.max_tool_description_length
            if cfg.max_tool_description_length is not None
            else (1000 if strict_bounds else None)
        )
        max_param = (
            cfg.max_param_description_length
            if cfg.max_param_description_length is not None
            else (750 if strict_bounds else None)
        )
        max_output = (
            cfg.max_output_field_description_length
            if cfg.max_output_field_description_length is not None
            else (300 if strict_bounds else None)
        )
        violations = validate_tool_descriptions(
            tools,
            max_tool_description_length=max_tool,
            max_param_description_length=max_param,
            max_output_field_description_length=max_output,
        )
        if violations:
            raise click.ClickException("\n".join(violations))

    if output_path is not None:
        rendered = format_json({"tools": tools}, indent=indent)
        Path(output_path).write_text(rendered + "\n", encoding="utf-8")
    else:
        echo_json({"tools": tools}, indent=indent)


@mcp_group.command(name="export-aistudio")  # type: ignore[untyped-decorator]
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(path_type=Path),
    required=True,
    help="Target directory or .zip archive path for the exported Google AI Studio Build project.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["auto", "dir", "zip"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Export output format (auto infers zip when --output ends with .zip).",
)
@click.option(
    "--app-name",
    default=None,
    help="Optional display name override for metadata.json and package.json.",
)
@click.option(
    "--description",
    default=None,
    help="Optional description override for metadata.json and README.md.",
)
@click.option(
    "--overwrite/--no-overwrite",
    default=False,
    show_default=True,
    help="Overwrite an existing archive or write into a non-empty directory.",
)
def export_aistudio(
    ctx: "click.Context",
    output_path: "Path",
    output_format: "str",
    app_name: "str | None",
    description: "str | None",
    overwrite: "bool",
) -> "None":
    """Export a Google AI Studio Build compatible React/Vite project from this MCP app."""
    from litestar_mcp.mcp.ui.aistudio import AIStudioExportConfig, export_aistudio_project

    app = _get_ctx_app(ctx)
    export_config = AIStudioExportConfig(app_name=app_name, description=description)
    try:
        result = export_aistudio_project(
            app,
            output_path,
            output_format=cast("Literal['auto', 'dir', 'zip']", output_format.lower()),
            config=export_config,
            overwrite=overwrite,
        )
    except (FileExistsError, IsADirectoryError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    echo(
        f"Exported AI Studio Build project ({result.output_format}) to {result.output_path}: "
        f"{len(result.files_written)} file(s), {result.tool_count} tool(s), "
        f"{result.resource_count} resource(s), {result.surface_count} surface(s)."
    )


@mcp_group.command(name="validate")  # type: ignore[untyped-decorator]
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit the readiness report as formatted JSON.",
)
@click.option(
    "--strict",
    is_flag=True,
    default=False,
    help="Treat readiness warnings as errors and exit non-zero.",
)
@click.option(
    "--require-oauth",
    is_flag=True,
    default=False,
    help="Fail validation when MCPConfig.oauth is not configured.",
)
@click.option(
    "--require-annotations",
    is_flag=True,
    default=False,
    help="Fail validation when any tool omits core ToolAnnotations hints.",
)
@click.option(
    "--max-tool-name-length",
    type=int,
    default=MAX_MCP_TOOL_NAME_LENGTH,
    show_default=True,
    help="Maximum allowed tool name length in characters.",
)
@click.option(
    "--max-tool-description-length",
    type=int,
    default=None,
    help="Override maximum tool description length in characters.",
)
@click.option(
    "--max-param-description-length",
    type=int,
    default=None,
    help="Override maximum input parameter description length in characters.",
)
@click.option(
    "--max-output-field-description-length",
    type=int,
    default=None,
    help="Override maximum output field description length in characters.",
)
def validate_command(
    ctx: "click.Context",
    as_json: "bool",
    strict: "bool",
    require_oauth: "bool",
    require_annotations: "bool",
    max_tool_name_length: "int",
    max_tool_description_length: "int | None",
    max_param_description_length: "int | None",
    max_output_field_description_length: "int | None",
) -> "None":
    """Validate MCP tool schemas, annotations, description bounds, and OAuth readiness."""
    app = _get_ctx_app(ctx)
    plugin = _get_ctx_plugin(ctx)
    report = validate_mcp_readiness(
        app,
        plugin=plugin,
        strict=strict,
        require_oauth=require_oauth,
        max_tool_name_length=max_tool_name_length,
        max_tool_description_length=max_tool_description_length,
        max_param_description_length=max_param_description_length,
        max_output_field_description_length=max_output_field_description_length,
        require_annotations=require_annotations,
    )
    if as_json:
        echo_json(report.to_dict(), indent=2)
    else:
        _render_readiness_summary(report)
    if not report.ok:
        ctx.exit(1)


def _render_readiness_summary(report: "ReadinessReport") -> "None":
    console = create_console()
    status_line = Text()
    status_line.append("PASS" if report.ok else "FAIL", style="bold green" if report.ok else "bold red")
    oauth_label = "configured" if report.oauth_configured else "not configured"
    status_line.append(
        f" MCP readiness: {report.tool_count} tool(s), OAuth {oauth_label}, "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)."
    )
    console.print(status_line)
    for issue in report.issues:
        level = "ERROR" if issue.severity == "error" else "WARNING"
        style = "bold red" if issue.severity == "error" else "yellow"
        issue_line = Text()
        issue_line.append(f"[{level}]", style=style)
        issue_line.append(f" {issue.code} ({issue.target}): {issue.message}")
        console.print(issue_line)
        if issue.remediation:
            console.print(Text(f"  remediation: {issue.remediation}", style="dim"))


@mcp_group.command(name="bridge")  # type: ignore[untyped-decorator]
@click.option(
    "--endpoint",
    help="Full MCP Streamable HTTP endpoint URL. Overrides --base-url and the app's MCPConfig.base_path.",
)
@click.option(
    "--base-url",
    help="Base URL of the already-running Litestar app. Defaults to LITESTAR_HOST/LITESTAR_PORT or http://127.0.0.1:8000.",
)
@click.option("--header", "header_values", multiple=True, help="Static HTTP header as 'Name: value'.")
@click.option("--bearer-env", help="Environment variable containing the bearer token.")
@click.option("--bearer-cmd", help="Command whose stdout returns the bearer token.")
@click.option(
    "--header-name", default=DEFAULT_AUTH_HEADER_NAME, show_default=True, help="Header used for bearer tokens."
)
@click.option(
    "--token-prefix", default=BEARER_TOKEN_PREFIX, show_default=True, help="Prefix prepended to bearer token values."
)
@click.option(
    "--timeout", default=30.0, show_default=True, type=float, help="HTTP connect/write/pool timeout in seconds."
)
@click.option(
    "--sse-read-timeout",
    default=300.0,
    show_default=True,
    type=float,
    help="SSE stream read timeout in seconds. Use 0 for no quiet-period timeout.",
)
@click.option(
    "--max-message-size",
    default=bridge_transport.DEFAULT_MAX_STDIN_MESSAGE_SIZE,
    show_default=True,
    type=int,
    help="Maximum bytes for one JSON-RPC message, from stdin or from the server. Use -1 to disable the limit.",
)
def _bridge_command(
    ctx: "click.Context",
    endpoint: "str | None",
    base_url: "str | None",
    header_values: "tuple[str, ...]",
    bearer_env: "str | None",
    bearer_cmd: "str | None",
    header_name: "str",
    token_prefix: "str",
    timeout: "float",
    sse_read_timeout: "float",
    max_message_size: "int",
) -> "None":
    """Proxy local stdio JSON-RPC to this Litestar app's MCP endpoint."""
    plugin = _get_ctx_plugin(ctx)
    resolved_endpoint = _resolve_bridge_endpoint(
        plugin=plugin,
        env=_get_ctx_env(ctx),
        endpoint=endpoint,
        base_url=base_url,
    )
    _run_bridge_from_options(
        endpoint=resolved_endpoint,
        header_values=header_values,
        bearer_env=bearer_env,
        bearer_cmd=bearer_cmd,
        header_name=header_name,
        token_prefix=token_prefix,
        timeout=timeout,
        sse_read_timeout=sse_read_timeout,
        max_message_size=max_message_size,
    )


@mcp_group.command(name="stdio")  # type: ignore[untyped-decorator]
@click.option("--header", "header_values", multiple=True, help="Static HTTP header as 'Name: value'.")
@click.option("--bearer-env", help="Environment variable containing the bearer token.")
@click.option("--bearer-cmd", help="Command whose stdout returns the bearer token.")
@click.option(
    "--header-name", default=DEFAULT_AUTH_HEADER_NAME, show_default=True, help="Header used for bearer tokens."
)
@click.option(
    "--token-prefix", default=BEARER_TOKEN_PREFIX, show_default=True, help="Prefix prepended to bearer token values."
)
@click.option(
    "--sse-read-timeout",
    default=300.0,
    show_default=True,
    type=float,
    help="Subscription stream read timeout in seconds.",
)
@click.option(
    "--max-message-size",
    default=bridge_transport.DEFAULT_MAX_STDIN_MESSAGE_SIZE,
    show_default=True,
    type=int,
    help="Maximum bytes for one JSON-RPC message, from stdin or from the server. Use -1 to disable the limit.",
)
def _stdio_command(
    ctx: "click.Context",
    header_values: "tuple[str, ...]",
    bearer_env: "str | None",
    bearer_cmd: "str | None",
    header_name: "str",
    token_prefix: "str",
    sse_read_timeout: "float",
    max_message_size: "int",
) -> "None":
    """Serve this Litestar app's MCP endpoint to a local stdio client in-process."""
    _run_stdio_from_options(
        app=_get_ctx_app(ctx),
        header_values=header_values,
        bearer_env=bearer_env,
        bearer_cmd=bearer_cmd,
        header_name=header_name,
        token_prefix=token_prefix,
        sse_read_timeout=sse_read_timeout,
        max_message_size=max_message_size,
    )


class _BufferedByteSendStream(ByteSendStream):
    def __init__(self, buffer: "Any") -> "None":
        self._buffer = buffer

    async def send(self, item: "bytes") -> "None":
        def write() -> None:
            self._buffer.write(item)
            self._buffer.flush()

        await run_sync_in_worker_thread(write, abandon_on_cancel=True)

    async def aclose(self) -> "None":
        return None


def _get_ctx_app(ctx: "click.Context") -> "Litestar":
    obj = ctx.obj
    if isinstance(obj, dict):
        return cast("Litestar", obj["app"])
    if callable(obj):
        obj = obj()
        ctx.obj = obj
    env = cast("LitestarEnv", obj)
    return env.app


def _filter_entries(
    entries: "Mapping[str, _EntryT]",
    plugin: "LitestarMCP",
    *,
    get_handler: "Callable[[_EntryT], Any] | None" = None,
) -> "dict[str, _EntryT]":
    return {
        name: entry
        for name, entry in entries.items()
        if should_include_handler(
            name,
            handler_tags(get_handler(entry) if get_handler is not None else entry),
            plugin.config,
        )
    }


def _get_ctx_plugin(ctx: "click.Context") -> "LitestarMCP":
    plugin = ctx.meta.get("mcp_plugin")
    if plugin is not None:
        return cast("LitestarMCP", plugin)
    obj = ctx.obj
    if isinstance(obj, dict) and "plugin" in obj:
        return cast("LitestarMCP", obj["plugin"])
    return get_mcp_plugin(_get_ctx_app(ctx))


def _get_ctx_env(ctx: "click.Context") -> "LitestarEnv | None":
    obj = ctx.obj
    if isinstance(obj, dict):
        return cast("LitestarEnv | None", obj.get("env"))
    if callable(obj):
        obj = obj()
        ctx.obj = obj
    return cast("LitestarEnv", obj)


def _build_cli_options(
    handler: "BaseRouteHandler",
    fn: "Callable[..., Any]",
    typed_parameters: "tuple[AdvertisedHandlerParameter, ...] | None",
) -> "list[click.Option]":
    options: list[click.Option] = []
    seen: set[str] = set()
    typed_options_by_wire: dict[str, click.Option] = {}
    if typed_parameters is None:
        di_params: set[str] = set()
        with contextlib.suppress(Exception):
            di_params = {str(key) for key in resolve_handler_dependencies(handler)}
        for param in inspect.signature(fn).parameters.values():
            if param.name not in di_params:
                _append_cli_option(options, seen, param.name, param)
    else:
        for parameter in typed_parameters:
            name = parameter.python_name
            param = inspect.Parameter(
                name, inspect.Parameter.KEYWORD_ONLY, default=parameter.default, annotation=parameter.annotation
            )
            _append_cli_option(options, seen, name, param, typed=True)
            typed_options_by_wire[parameter.wire_name] = options[-1]

    for name, param in iter_dependency_input_parameters(handler):
        provider_parameter = advertise_parameter(param) if typed_parameters is not None else None
        overlapping = (
            typed_options_by_wire.get(provider_parameter.wire_name) if provider_parameter is not None else None
        )
        if overlapping is None:
            if provider_parameter is not None:
                param = param.replace(default=provider_parameter.default)
            _append_cli_option(options, seen, name, param)
        else:
            if name not in seen:
                overlapping.opts.append(f"--{name}")
                seen.add(name)
            if provider_parameter is not None and provider_parameter.required:
                overlapping.required = True
    return options


def _append_cli_option(
    params: "list[click.Option]",
    seen: "set[str]",
    name: "str",
    param: "inspect.Parameter",
    *,
    typed: "bool" = False,
) -> "None":
    """Append a ``click.Option`` derived from a handler/provider parameter."""
    if name in seen:
        return
    seen.add(name)
    annotation = param.annotation
    is_json = (
        annotation in {dict, list, set}
        or hasattr(annotation, "__origin__")
        or (hasattr(annotation, "__module__") and annotation.__module__ != "builtins")
    )
    help_text = f"Type: {getattr(annotation, '__name__', str(annotation))}"
    if is_json:
        help_text += ". Pass as JSON string if complex type."
    option_kwargs: dict[str, Any] = {
        "help": help_text,
        "required": param.default is inspect.Parameter.empty,
    }
    if not typed and annotation is bool and param.default is not inspect.Parameter.empty:
        option_kwargs["is_flag"] = True
        option_kwargs["default"] = param.default
        option_kwargs.pop("required", None)
    declarations = [f"--{name}"]
    if typed and name in RESERVED_KWARGS:
        declarations.append(f"--_mcp_param_{name}")
    params.append(click.Option(declarations, **option_kwargs))  # pyright: ignore


def _parse_cli_kwargs(
    kwargs: "dict[str, Any]",
    typed_parameters: "tuple[AdvertisedHandlerParameter, ...] | None" = None,
) -> "dict[str, Any]":  # pragma: no cover
    if typed_parameters is not None:
        kwargs = dict(kwargs)
        function_args: dict[str, Any] = {}
        for param in typed_parameters:
            if param.python_name not in kwargs:
                continue
            value = kwargs.pop(param.python_name)
            annotation, _ = _unwrap_annotated(param.annotation)
            union_args = get_args(annotation)
            nullable = annotation is type(None) or type(None) in union_args
            accepts_bool = annotation is bool or bool in union_args
            if value == "null" and nullable:
                parsed_value: Any = None
            elif accepts_bool and value in ("true", "false"):
                parsed_value = value == "true"
            else:
                parsed_value = value
            function_args[param.wire_name] = parsed_value
        kwargs.update(function_args)

    parsed_kwargs: dict[str, Any] = {}
    for key, value in kwargs.items():
        if value is None:
            parsed_kwargs[key] = value
            continue

        try:
            if isinstance(value, str) and value.startswith(("{", "[")):
                parsed_kwargs[key] = decode_json(value)
            else:
                parsed_kwargs[key] = value
        except (SerializationException, TypeError):
            parsed_kwargs[key] = value
    return parsed_kwargs


def _display_result(console: "Any", result: "Any") -> "None":  # pragma: no cover
    if isinstance(result, str):
        console.print(result)
    else:
        echo_json(result, pretty=True, console=console)


def _default_bridge_base_url(env: "LitestarEnv | None") -> "str":
    host = getattr(env, "host", None) or "127.0.0.1"
    port = getattr(env, "port", None) or 8000
    if "://" in host:
        return host.rstrip("/")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _join_base_url_and_path(base_url: "str", path: "str") -> "str":
    base = base_url.rstrip("/")
    route_path = path.strip("/")
    return f"{base}/{route_path}" if route_path else base


def _resolve_bridge_endpoint(
    *,
    plugin: "LitestarMCP",
    env: "LitestarEnv | None",
    endpoint: "str | None",
    base_url: "str | None",
) -> "str":
    if endpoint:
        return endpoint
    return _join_base_url_and_path(base_url or _default_bridge_base_url(env), plugin.config.base_path)


def _parse_header(value: str) -> tuple[str, str]:
    if ":" not in value:
        msg = "Headers must use 'Name: value' format."
        raise click.BadParameter(msg)
    name, header_value = value.split(":", 1)
    name = name.strip()
    if not name:
        msg = "Header name cannot be empty."
        raise click.BadParameter(msg)
    return name, header_value.strip()


def _headers_from_options(values: tuple[str, ...]) -> dict[str, str]:
    return dict(_parse_header(value) for value in values)


def _token_provider_from_env(variable_name: str) -> Callable[[], str]:
    def provide_token() -> str:
        value = os.getenv(variable_name)
        if value is None:
            msg = f"Environment variable {variable_name!r} is not set."
            raise click.ClickException(msg)
        cleaned = value.strip()
        if "\r" in cleaned or "\n" in cleaned:
            msg = f"Environment variable {variable_name!r} must not contain newline characters."
            raise click.ClickException(msg)
        return cleaned

    return provide_token


def _token_provider_from_cmd(command: str) -> Callable[[], str]:
    args = shlex.split(command)
    if not args:
        msg = "--bearer-cmd cannot be empty."
        raise click.BadParameter(msg)

    def provide_token() -> str:
        completed = subprocess.run(  # noqa: S603
            args,
            check=True,
            capture_output=True,
            text=True,
            timeout=_BEARER_CMD_TIMEOUT_SECONDS,
        )
        cleaned = completed.stdout.strip()
        if "\r" in cleaned or "\n" in cleaned:
            msg = "--bearer-cmd output must not contain newline characters."
            raise click.ClickException(msg)
        return cleaned

    return provide_token


def _resolve_token_provider(bearer_env: "str | None", bearer_cmd: "str | None") -> "TokenProvider | None":
    if bearer_env is not None and bearer_cmd is not None:
        msg = "--bearer-env and --bearer-cmd are mutually exclusive."
        raise click.UsageError(msg)
    if bearer_env is not None:
        if not bearer_env.strip():
            msg = "--bearer-env cannot be empty."
            raise click.BadParameter(msg)
        return _token_provider_from_env(bearer_env)
    if bearer_cmd is not None:
        return _token_provider_from_cmd(bearer_cmd)
    return None


def _run_bridge_from_options(
    *,
    endpoint: str,
    header_values: tuple[str, ...],
    bearer_env: str | None,
    bearer_cmd: str | None,
    header_name: str,
    token_prefix: str,
    timeout: float,
    sse_read_timeout: float,
    max_message_size: int,
) -> None:
    headers = _headers_from_options(header_values)
    token_provider = _resolve_token_provider(bearer_env, bearer_cmd)

    stdout = _BufferedByteSendStream(sys.stdout.buffer)
    with contextlib.redirect_stdout(sys.stderr):
        exit_code = bridge_transport.run_bridge(
            endpoint=endpoint,
            headers=headers,
            token_provider=token_provider,
            header_name=header_name,
            token_prefix=token_prefix,
            timeout=timeout,
            sse_read_timeout=sse_read_timeout,
            max_message_size=max_message_size,
            stdout=stdout,
            stderr=sys.stderr,
        )
    raise ClickExit(exit_code)


def _run_stdio_from_options(
    *,
    app: "Litestar",
    header_values: "tuple[str, ...]",
    bearer_env: "str | None",
    bearer_cmd: "str | None",
    header_name: "str",
    token_prefix: "str",
    sse_read_timeout: "float",
    max_message_size: "int",
) -> "None":
    token_provider = _resolve_token_provider(bearer_env, bearer_cmd)
    headers = _headers_from_options(header_values)
    stdout = _BufferedByteSendStream(sys.stdout.buffer)
    with contextlib.redirect_stdout(sys.stderr):
        exit_code = stdio_transport.run_stdio(
            app,
            headers=headers,
            token_provider=token_provider,
            header_name=header_name,
            token_prefix=token_prefix,
            sse_read_timeout=sse_read_timeout,
            max_message_size=max_message_size,
            stdout=stdout,
            stderr=sys.stderr,
        )
    raise ClickExit(exit_code)


def __getattr__(name: str) -> Any:
    target = _LAZY_CLI_EXPORTS.get(name)
    if target is not None:
        module_path, attr_name = target
        module = importlib.import_module(module_path)
        return getattr(module, attr_name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})

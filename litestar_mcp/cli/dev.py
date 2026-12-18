"""Development server and optional MCP Inspector launcher (`litestar mcp dev`)."""

import contextlib
import importlib.util
import shlex
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any, Literal, cast

import msgspec

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

try:
    import rich_click as click
except ImportError:  # pragma: no cover
    import click  # type: ignore[no-redef]

__all__ = (
    "DevServerPlan",
    "build_dev_plan",
    "dev_command",
    "resolve_asgi_server",
    "run_dev_server",
)

_MAX_TCP_PORT = 65535
_PROCESS_SHUTDOWN_TIMEOUT_SECONDS = 5.0


class DevServerPlan(msgspec.Struct, frozen=True, kw_only=True):
    """Execution plan for running the MCP development server and optional inspector."""

    app_path: str
    """Import path to the target Litestar application (`module:app`)."""
    host: str
    """Hostname or IP address bound by the ASGI server."""
    port: int
    """TCP port bound by the ASGI server."""
    endpoint_url: str
    """Full HTTP URL for the mounted MCP endpoint."""
    server: Literal["uvicorn", "granian"]
    """Resolved ASGI server runner (`"uvicorn"` or `"granian"`)."""
    reload: bool
    """Whether file-watch auto-reload is enabled."""
    server_argv: tuple[str, ...]
    """Command-line argument vector used to launch the ASGI server."""
    inspector_argv: tuple[str, ...] | None = None
    """Optional command-line argument vector used to launch the MCP Inspector."""


def resolve_asgi_server(preferred: "Literal['auto', 'uvicorn', 'granian']" = "auto") -> "Literal['uvicorn', 'granian']":
    """Resolve an installed ASGI server runner for `litestar mcp dev`.

    Args:
        preferred: Requested runner (`"auto"`, `"uvicorn"`, or `"granian"`).

    Returns:
        Resolved runner name (`"uvicorn"` or `"granian"`).

    Raises:
        RuntimeError: If the requested runner (or both runners for `"auto"`) is absent.
        ValueError: If `preferred` is not `"auto"`, `"uvicorn"`, or `"granian"`.
    """
    if preferred not in {"auto", "uvicorn", "granian"}:
        msg = f"Unsupported ASGI server {preferred!r}; expected 'auto', 'uvicorn', or 'granian'."  # type: ignore[unreachable]
        raise ValueError(msg)

    has_uvicorn = importlib.util.find_spec("uvicorn") is not None
    has_granian = importlib.util.find_spec("granian") is not None

    if preferred == "auto":
        if has_uvicorn:
            return "uvicorn"
        if has_granian:
            return "granian"
        msg = "No supported ASGI server found. Install one with `uv add uvicorn` or `uv add granian`."
        raise RuntimeError(msg)

    if preferred == "uvicorn":
        if not has_uvicorn:
            msg = "ASGI server 'uvicorn' is not installed. Install it with `uv add uvicorn`."
            raise RuntimeError(msg)
        return "uvicorn"

    if not has_granian:
        msg = "ASGI server 'granian' is not installed. Install it with `uv add granian`."
        raise RuntimeError(msg)
    return "granian"


def _format_endpoint_url(*, host: "str", port: "int", base_path: "str") -> "str":
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    base_url = f"http://{formatted_host}:{port}"
    route_path = base_path.strip("/")
    return f"{base_url}/{route_path}" if route_path else base_url


def build_dev_plan(
    *,
    app_path: "str",
    base_path: "str",
    host: "str" = "127.0.0.1",
    port: "int" = 8000,
    reload: "bool" = True,
    reload_dirs: "Sequence[str]" = (),
    server: "Literal['auto', 'uvicorn', 'granian']" = "auto",
    launch_inspector: "bool" = False,
    inspector_command: "str | None" = None,
) -> "DevServerPlan":
    """Build a validated execution plan for `litestar mcp dev`.

    Args:
        app_path: Import path to the Litestar application (`module:app`).
        base_path: Mounted MCP route prefix (for example, `"/mcp"`).
        host: Hostname or IP address to bind.
        port: TCP port in `1..65535`.
        reload: Whether to enable auto-reload on file changes.
        reload_dirs: Optional directories watched for reload changes.
        server: Preferred ASGI server (`"auto"`, `"uvicorn"`, or `"granian"`).
        launch_inspector: Whether to include an MCP Inspector subprocess command.
        inspector_command: Optional custom command string for the inspector.

    Returns:
        Immutable `DevServerPlan` describing the endpoint and subprocess commands.

    Raises:
        ValueError: If `app_path`, `host`, `port`, or `inspector_command` is invalid.
        RuntimeError: If no ASGI server is available or `npx` is missing when needed.
    """
    cleaned_app_path = app_path.strip()
    if not cleaned_app_path:
        msg = "Application path is required; pass --app module:app."
        raise ValueError(msg)

    cleaned_host = host.strip()
    if not cleaned_host:
        msg = "Host cannot be empty."
        raise ValueError(msg)

    if isinstance(port, bool) or not 1 <= port <= _MAX_TCP_PORT:
        msg = f"Invalid port {port!r}; expected an integer between 1 and {_MAX_TCP_PORT}."
        raise ValueError(msg)

    resolved_server = resolve_asgi_server(server)
    endpoint_url = _format_endpoint_url(host=cleaned_host, port=port, base_path=base_path)

    cleaned_reload_dirs = tuple(directory for directory in reload_dirs if directory)
    if resolved_server == "uvicorn":
        server_argv: tuple[str, ...] = (
            sys.executable,
            "-m",
            "uvicorn",
            cleaned_app_path,
            "--host",
            cleaned_host,
            "--port",
            str(port),
            *(("--reload",) if reload else ()),
            *(flag for directory in cleaned_reload_dirs for flag in ("--reload-dir", directory)),
        )
    else:
        server_argv = (
            sys.executable,
            "-m",
            "granian",
            "--interface",
            "asgi",
            "--host",
            cleaned_host,
            "--port",
            str(port),
            *(("--reload",) if reload else ()),
            *(flag for directory in cleaned_reload_dirs for flag in ("--reload-paths", directory)),
            cleaned_app_path,
        )

    inspector_argv: tuple[str, ...] | None = None
    if launch_inspector:
        if inspector_command is not None:
            parsed_inspector = shlex.split(inspector_command)
            if not parsed_inspector:
                msg = "--inspector-command cannot be empty."
                raise ValueError(msg)
            inspector_argv = tuple(parsed_inspector)
        else:
            npx_path = shutil.which("npx")
            if npx_path is None:
                msg = (
                    "Could not find 'npx' on PATH. Install Node.js or pass --inspector-command "
                    "to launch the MCP Inspector."
                )
                raise RuntimeError(msg)
            inspector_argv = (npx_path, "--yes", "@modelcontextprotocol/inspector", endpoint_url)

    return DevServerPlan(
        app_path=cleaned_app_path,
        host=cleaned_host,
        port=port,
        endpoint_url=endpoint_url,
        server=resolved_server,
        reload=reload,
        server_argv=server_argv,
        inspector_argv=inspector_argv,
    )


def _terminate_process(proc: "Any") -> "None":
    if proc is None:
        return
    poll = getattr(proc, "poll", None)
    if callable(poll) and poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=_PROCESS_SHUTDOWN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=_PROCESS_SHUTDOWN_TIMEOUT_SECONDS)
    except OSError:
        return


def run_dev_server(plan: "DevServerPlan", *, spawn: "Callable[..., Any] | None" = None) -> "int":
    """Launch the planned ASGI server and optional MCP Inspector subprocesses.

    Args:
        plan: Execution plan built by `build_dev_plan`.
        spawn: Optional subprocess factory receiving an explicit argument list (never `shell=True`).

    Returns:
        Server exit code, or `0` when interrupted via `KeyboardInterrupt`.
    """
    launcher = spawn if spawn is not None else subprocess.Popen
    server_proc: Any = None
    inspector_proc: Any = None
    try:
        server_proc = launcher(list(plan.server_argv))
        if plan.inspector_argv is not None:
            inspector_proc = launcher(list(plan.inspector_argv))
        return int(server_proc.wait())
    except KeyboardInterrupt:
        return 0
    finally:
        _terminate_process(inspector_proc)
        _terminate_process(server_proc)


@click.command(name="dev")
@click.option("--host", default="127.0.0.1", show_default=True, help="Host interface to bind.")
@click.option("--port", type=int, default=8000, show_default=True, help="Port to bind.")
@click.option("--reload/--no-reload", default=True, show_default=True, help="Enable live code reload.")
@click.option("--reload-dir", "reload_dirs", multiple=True, help="Additional directory to watch for reload.")
@click.option(
    "--server",
    type=click.Choice(["auto", "uvicorn", "granian"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="ASGI server runner to execute.",
)
@click.option(
    "--inspector/--no-inspector",
    default=False,
    show_default=True,
    help="Launch the MCP Inspector alongside the dev server.",
)
@click.option("--inspector-command", default=None, help="Override command used to launch the MCP Inspector.")
@click.option("--dry-run", is_flag=True, default=False, help="Print planned commands without spawning processes.")
@click.pass_context
def dev_command(
    ctx: "click.Context",
    host: "str",
    port: "int",
    reload: "bool",
    reload_dirs: "tuple[str, ...]",
    server: "str",
    inspector: "bool",
    inspector_command: "str | None",
    dry_run: "bool",
) -> "None":
    """Run the Litestar MCP app with live reload and optional MCP Inspector."""
    from litestar_mcp.mcp.cli import _get_ctx_env, _get_ctx_plugin

    try:
        env = _get_ctx_env(ctx)
        app_path = getattr(env, "app_path", None) if env is not None else None
        if not isinstance(app_path, str) or not app_path.strip():
            msg = "Application path is required; pass --app module:app."
            raise click.ClickException(msg)
        plugin = _get_ctx_plugin(ctx)
        plan = build_dev_plan(
            app_path=app_path,
            base_path=plugin.config.base_path,
            host=host,
            port=port,
            reload=reload,
            reload_dirs=reload_dirs,
            server=cast("Literal['auto', 'uvicorn', 'granian']", server.lower()),
            launch_inspector=inspector,
            inspector_command=inspector_command,
        )
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Endpoint: {plan.endpoint_url}")
    click.echo(f"Server ({plan.server}): {shlex.join(plan.server_argv)}")
    if plan.inspector_argv is not None:
        click.echo(f"Inspector: {shlex.join(plan.inspector_argv)}")

    if dry_run:
        return

    try:
        exit_code = run_dev_server(plan)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc
    if exit_code != 0:
        ctx.exit(exit_code)

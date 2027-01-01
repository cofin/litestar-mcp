"""CLI commands for the `LitestarACP` plugin."""

import contextlib
import sys
from typing import TYPE_CHECKING

import anyio

from litestar_mcp._cli_compat import (
    load_click_core,
    load_click_module,
    load_litestar_cli_primitives,
)
from litestar_mcp.acp import bridge as bridge_transport
from litestar_mcp.acp.bridge import (
    BEARER_TOKEN_PREFIX,
    DEFAULT_ACP_MAX_MESSAGE_BYTES,
    DEFAULT_AUTH_HEADER_NAME,
)
from litestar_mcp.acp.stdio import create_stdin_stream, create_stdout_stream, run_acp_stdio_async
from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.mcp.cli import (
    _default_bridge_base_url,
    _get_ctx_app,
    _get_ctx_env,
    _headers_from_options,
    _join_base_url_and_path,
    _resolve_token_provider,
)

if TYPE_CHECKING:
    import click
    from litestar import Litestar
    from litestar.cli._utils import LitestarGroup

    from litestar_mcp.acp.plugin import LitestarACP
else:
    click = load_click_module()
    LitestarGroup = load_litestar_cli_primitives().group

_, ClickExit = load_click_core()

__all__ = (
    "acp_bridge",
    "acp_group",
    "acp_stdio",
    "get_acp_plugin",
)


def get_acp_plugin(app: "Litestar") -> "LitestarACP":
    """Retrieve the registered `LitestarACP` plugin from a Litestar application.

    Imports `LitestarACP` locally to break the circular import between
    `litestar_mcp.acp.plugin` and `litestar_mcp.acp.cli`.

    Args:
        app: The Litestar application instance.

    Returns:
        The registered `LitestarACP` plugin instance.

    Raises:
        RuntimeError: If `LitestarACP` is not installed on `app`.
    """
    from litestar_mcp.acp.plugin import LitestarACP

    with contextlib.suppress(KeyError):
        return app.plugins.get(LitestarACP)
    msg = "Failed to initialize ACP commands. The required LitestarACP plugin is missing."
    raise RuntimeError(msg)


def _resolve_acp_bridge_url(
    *,
    ctx: "click.Context",
    endpoint: "str | None",
    base_url: "str | None",
) -> "str":
    if endpoint:
        return endpoint
    plugin = get_acp_plugin(_get_ctx_app(ctx))
    env = _get_ctx_env(ctx)
    return _join_base_url_and_path(base_url or _default_bridge_base_url(env), plugin.config.path)


def _run_acp_bridge_from_options(
    *,
    url: "str",
    header_values: "tuple[str, ...]",
    bearer_env: "str | None",
    bearer_cmd: "str | None",
    header_name: "str",
    token_prefix: "str",
    max_message_size: "int",
) -> "None":
    headers = _headers_from_options(header_values)
    token_provider = _resolve_token_provider(bearer_env, bearer_cmd)
    stdout = create_stdout_stream()
    with contextlib.redirect_stdout(sys.stderr):
        try:
            exit_code = bridge_transport.run_acp_bridge(
                url=url,
                headers=headers,
                token_provider=token_provider,
                header_name=header_name,
                token_prefix=token_prefix,
                max_message_bytes=max_message_size,
                stdout=stdout,
                stderr=sys.stderr,
            )
        except MissingDependencyError as exc:
            raise click.ClickException(str(exc)) from exc
    raise ClickExit(exit_code)


@click.group(cls=LitestarGroup, name="acp")
def acp_group() -> "None":
    """Manage Agent Client Protocol (ACP) transports and endpoints."""


def _acp_stdio_callback(app: "Litestar") -> "None":
    """Serve this Litestar app's ACP agent over newline-delimited stdio."""
    plugin = get_acp_plugin(app)
    inbound = create_stdin_stream()
    outbound = create_stdout_stream()

    async def _serve() -> "None":
        async with app.lifespan():
            await run_acp_stdio_async(
                plugin.service,
                config=plugin.config,
                receive_stream=inbound,
                send_stream=outbound,
            )

    with contextlib.redirect_stdout(sys.stderr), contextlib.suppress(KeyboardInterrupt):
        anyio.run(_serve)


@click.option(
    "--endpoint",
    default=None,
    help="Full ACP WebSocket or HTTP endpoint URL. Overrides --base-url and the app's ACPConfig.path.",
)
@click.option(
    "--base-url",
    default=None,
    help="Base URL of the already-running Litestar app. Defaults to LITESTAR_HOST/LITESTAR_PORT or http://127.0.0.1:8000.",
)
@click.option("--header", "header_values", multiple=True, help="Static HTTP header as 'Name: value'.")
@click.option("--bearer-env", default=None, help="Environment variable containing the bearer token.")
@click.option("--bearer-cmd", default=None, help="Command whose stdout returns the bearer token.")
@click.option(
    "--header-name",
    default=DEFAULT_AUTH_HEADER_NAME,
    show_default=True,
    help="Header used for bearer tokens.",
)
@click.option(
    "--token-prefix",
    default=BEARER_TOKEN_PREFIX,
    show_default=True,
    help="Prefix prepended to bearer token values.",
)
@click.option(
    "--max-message-size",
    default=DEFAULT_ACP_MAX_MESSAGE_BYTES,
    show_default=True,
    type=int,
    help="Maximum bytes for one JSON-RPC message.",
)
def _acp_bridge_callback(
    ctx: "click.Context",
    endpoint: "str | None",
    base_url: "str | None",
    header_values: "tuple[str, ...]",
    bearer_env: "str | None",
    bearer_cmd: "str | None",
    header_name: "str",
    token_prefix: "str",
    max_message_size: "int",
) -> "None":
    """Bridge local stdio JSON-RPC to this Litestar app's ACP WebSocket endpoint."""
    url = _resolve_acp_bridge_url(ctx=ctx, endpoint=endpoint, base_url=base_url)
    _run_acp_bridge_from_options(
        url=url,
        header_values=header_values,
        bearer_env=bearer_env,
        bearer_cmd=bearer_cmd,
        header_name=header_name,
        token_prefix=token_prefix,
        max_message_size=max_message_size,
    )


acp_stdio: "click.Command" = acp_group.command(name="stdio")(_acp_stdio_callback)
acp_bridge: "click.Command" = acp_group.command(name="bridge")(_acp_bridge_callback)

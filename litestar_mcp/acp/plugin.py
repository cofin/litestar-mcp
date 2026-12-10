"""Litestar plugin for Agent Client Protocol (ACP) integration."""

from typing import TYPE_CHECKING, Any

from litestar.channels import ChannelsPlugin
from litestar.di import Provide
from litestar.plugins import CLIPlugin, InitPluginProtocol

from litestar_mcp.acp.cli import acp_group
from litestar_mcp.acp.config import ACPConfig
from litestar_mcp.acp.http_transport import ACPHTTPConnectionManager
from litestar_mcp.acp.routes import create_acp_http_controller, create_acp_websocket_handler
from litestar_mcp.acp.service import ACPService
from litestar_mcp.acp.sessions import ACPSessionIndex
from litestar_mcp.agent.runtime import AgentRuntime
from litestar_mcp.core._streaming import StreamCleanupMiddleware
from litestar_mcp.mcp.plugin import LitestarMCP
from litestar_mcp.utils import resolve_app_store

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from click import Group
    from litestar.config.app import AppConfig

    from litestar_mcp.acp.models import AuthMethod, SessionConfigOption
    from litestar_mcp.agent.guards import TurnBudget
    from litestar_mcp.agent.models import ModelClient
    from litestar_mcp.agent.sessions import SessionStore
    from litestar_mcp.agent.spec import Agent, AgentGroup
    from litestar_mcp.mcp.skills import SkillCatalog

__all__ = ("LitestarACP",)


def _find_mcp_plugin(app_config: "AppConfig") -> "LitestarMCP | None":
    """Return the first registered `LitestarMCP` plugin on `app_config`, if any."""
    for plugin in app_config.plugins:
        if isinstance(plugin, LitestarMCP):
            return plugin
    return None


def _find_channels_plugin(app_config: "AppConfig") -> "ChannelsPlugin | None":
    """Return the first registered `ChannelsPlugin` on `app_config`, if any."""
    for plugin in app_config.plugins:
        if isinstance(plugin, ChannelsPlugin):
            return plugin
    return None


class LitestarACP(InitPluginProtocol, CLIPlugin):
    """Litestar plugin exposing an `Agent` or `AgentGroup` over Agent Client Protocol (ACP)."""

    def __init__(
        self,
        target: "Agent | AgentGroup | AgentRuntime",
        *,
        config: "ACPConfig | None" = None,
        default_model: "ModelClient | None" = None,
        budget: "TurnBudget | None" = None,
        sessions: "SessionStore | None" = None,
        session_index: "ACPSessionIndex | None" = None,
        skill_catalog: "SkillCatalog | None" = None,
        prompts: "Mapping[str, Any] | None" = None,
        config_options: "Sequence[SessionConfigOption] | None" = None,
        auth_methods: "Sequence[AuthMethod] | None" = None,
    ) -> "None":
        """Initialize the `LitestarACP` plugin.

        Args:
            target: An `Agent`, `AgentGroup`, or pre-built `AgentRuntime` to expose over ACP.
            config: Optional `ACPConfig` governing mount path, security policies, and limits.
            default_model: Optional default `ModelClient` used when wrapping `target` in an `AgentRuntime`.
            budget: Optional `TurnBudget` used when wrapping `target` in an `AgentRuntime`.
            sessions: Optional `SessionStore` used when wrapping `target` in an `AgentRuntime`.
            session_index: Optional explicit `ACPSessionIndex` for ACP session metadata persistence.
            skill_catalog: Optional `SkillCatalog` projected into ACP slash commands.
            prompts: Optional mapping of registered MCP prompts projected into ACP slash commands.
            config_options: Optional sequence of configurable `SessionConfigOption` entries.
            auth_methods: Optional sequence of `AuthMethod` descriptors advertised during `initialize`.
        """
        self._config: ACPConfig = config if config is not None else ACPConfig()
        self._runtime: AgentRuntime = (
            target
            if isinstance(target, AgentRuntime)
            else AgentRuntime(
                target,
                default_model=default_model,
                budget=budget,
                sessions=sessions,
            )
        )
        self._explicit_session_index: ACPSessionIndex | None = session_index
        self._explicit_skill_catalog: SkillCatalog | None = skill_catalog
        self._explicit_prompts: Mapping[str, Any] | None = prompts
        self._config_options: tuple[SessionConfigOption, ...] | None = (
            tuple(config_options) if config_options is not None else None
        )
        self._auth_methods: tuple[AuthMethod, ...] | None = tuple(auth_methods) if auth_methods is not None else None
        self._service: ACPService = ACPService(
            self._runtime,
            config=self._config,
            session_index=session_index,
            skill_catalog=skill_catalog,
            prompts=prompts,
            config_options=self._config_options,
            auth_methods=self._auth_methods,
        )
        self._http_connection_manager: ACPHTTPConnectionManager | None = None

    @property
    def config(self) -> "ACPConfig":
        """Active `ACPConfig` governing this plugin."""
        return self._config

    @property
    def runtime(self) -> "AgentRuntime":
        """Resolved `AgentRuntime` executing agent turns for this plugin."""
        return self._runtime

    @property
    def service(self) -> "ACPService":
        """Transport-agnostic `ACPService` handling ACP requests and notifications."""
        return self._service

    @property
    def http_connection_manager(self) -> "ACPHTTPConnectionManager | None":
        """Active `ACPHTTPConnectionManager` when `enable_http_transport` is enabled, else `None`."""
        return self._http_connection_manager

    def _provide_service(self) -> "ACPService":
        """Dependency provider returning the active `ACPService`."""
        return self._service

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Mount ACP route handlers, resolve app stores and MCP commands, and register DI providers.

        Args:
            app_config: Litestar application configuration being initialized.

        Returns:
            Updated `AppConfig` with the ACP WebSocket route, optional Streamable HTTP
            controller, and dependency providers registered.
        """
        session_index = self._explicit_session_index
        if session_index is None and self._config.store_name is not None:
            store = resolve_app_store(app_config, self._config.store_name)
            session_index = ACPSessionIndex(store=store, ttl_seconds=self._config.session_ttl_seconds)

        skill_catalog = self._explicit_skill_catalog
        prompts = self._explicit_prompts
        mcp_plugin = _find_mcp_plugin(app_config)
        if mcp_plugin is not None:
            if skill_catalog is None:
                skill_catalog = mcp_plugin.skill_catalog
            if prompts is None:
                prompts = mcp_plugin.discovered_prompts

        if (
            session_index is not self._explicit_session_index
            or skill_catalog is not self._explicit_skill_catalog
            or prompts is not self._explicit_prompts
        ):
            self._service = ACPService(
                self._runtime,
                config=self._config,
                session_index=session_index,
                skill_catalog=skill_catalog,
                prompts=prompts,
                config_options=self._config_options,
                auth_methods=self._auth_methods,
            )

        app_config.route_handlers.append(create_acp_websocket_handler(self._service, self._config))
        if self._config.enable_http_transport:
            channels = _find_channels_plugin(app_config)
            self._http_connection_manager = ACPHTTPConnectionManager(
                max_pending_rpc=self._config.max_pending_requests,
                rpc_timeout_seconds=self._config.client_rpc_timeout,
                channels=channels,
            )
            app_config.route_handlers.append(
                create_acp_http_controller(self._service, self._config, self._http_connection_manager)
            )
            if not any(isinstance(mw, StreamCleanupMiddleware) for mw in app_config.middleware):
                app_config.middleware.append(StreamCleanupMiddleware())
            app_config.on_startup.append(self._http_connection_manager.start)
            app_config.on_shutdown.append(self._http_connection_manager.close_all)
        app_config.dependencies.setdefault("acp_service", Provide(self._provide_service, sync_to_thread=False))
        app_config.signature_namespace.setdefault("ACPService", ACPService)
        return app_config

    def on_cli_init(self, cli: "Group") -> "None":
        """Register the `acp` Click command group on the Litestar CLI.

        Args:
            cli: Root Litestar Click command group.
        """
        cli.add_command(acp_group)
